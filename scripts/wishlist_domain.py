"""Wishlist W1 operations. Callers must supply independently trusted ingress context.

This is an in-process domain API, not a peer authenticator or production service.
It never fetches a URL, starts a collector or calls a model.
"""

import base64
import calendar
from dataclasses import asdict, dataclass
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
import hashlib
import hmac
import ipaddress
import json
import re
import sqlite3
from urllib.parse import urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo

from scripts.wishlist_contract import REQUEST_VALIDATOR
from scripts.wishlist_store import Store
from scripts.wishlist_money import cents, valid_price


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


@dataclass(frozen=True)
class IngressContext:
    """Constructed by trusted admission, never deserialized from a model proposal."""

    bot_id: str
    user_id: str
    chat_id: str
    message_id: str
    text_sha256: str
    platform: str = "telegram"

    def source(self):
        return {key: value for key, value in asdict(self).items() if key != "bot_id"}

    @property
    def request_id(self):
        return digest([self.bot_id, self.platform, self.user_id, self.chat_id, self.message_id])


def classification(details):
    if details.get("web_mode"):
        return []
    missing = [key for key in ("purpose", "purchase_mode") if not details.get(key)]
    if details.get("purpose") == "gift":
        if not details.get("recipient"):
            missing.append("recipient")
        if details.get("purchase_mode") == "recurring":
            missing.append("gift_recurring")
    elif details.get("purpose") == "self" and details.get("recipient") is not None:
        missing.append("self_recipient")
    return missing


def instant(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def stamp(value):
    if value.utcoffset() is None:
        raise ValueError("An aware clock is required")
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def next_month(value, zone):
    """Clip calendar day; fold=0 at overlap, move forward across a DST gap."""
    local = value.astimezone(zone)
    year, month = (local.year + 1, 1) if local.month == 12 else (local.year, local.month + 1)
    target = local.replace(year=year, month=month,
                           day=min(local.day, calendar.monthrange(year, month)[1]), fold=0)
    # The UTC roundtrip normalizes nonexistent local wall times forward.
    return target.astimezone(UTC)


def source_host(url):
    """Syntax/public-literal admission only; DNS/redirect checks belong to W3."""
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.port not in (None, 443)
            or parsed.fragment or "\\" in url or any(ord(c) <= 32 or ord(c) == 127 for c in url)):
        raise ValueError("Invalid source URL")
    host = parsed.hostname.encode("idna").decode("ascii").lower()
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if (len(host) > 253 or "." not in host or host.endswith((".localhost", ".local", ".internal", "."))
                or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part)
                       for part in host.split("."))):
            raise ValueError("Invalid source host")
    else:
        if not address.is_global:
            raise ValueError("Non-public source literal")
    return host


UNAVAILABLE_STOCK = ("out_of_stock", "discontinued")


def offer_state(offer, observation, stock, active, now):
    """Project the last evidence independently from the next scheduled check."""
    status, reason = offer["collection_status"], offer["collection_reason"]
    attempted = offer["last_attempt_at"]
    observed = observation["observed_at"] if observation else None
    if observed and (not stock or instant(observed) > instant(stock["checked_at"])):
        stock = {"availability": observation["availability"], "checked_at": observed}
    checked = stock.get("checked_at")
    unavailable = stock.get("availability") in UNAVAILABLE_STOCK
    if active and offer["next_collection_at"] and instant(offer["next_collection_at"]) + timedelta(hours=1) < now:
        status, reason = "stale", "schedule_overdue"
    elif status == "ok":
        # Old manual failures retained 'ok'. An invalid latest observation
        # must not promote the preceding valid price to a fresh quote either.
        if reason not in (None, "structured_offer_candidate", "source_out_of_stock"):
            status = "failed"
        elif (not attempted or checked != attempted
              or (reason != "source_out_of_stock" and (observed != attempted or not observation["is_latest"]))):
            status, reason = "failed", "offer_unverified"
    current = (active and status == "ok" and not unavailable and observed == attempted
               and reason != "source_out_of_stock")
    return {"collection_status": status, "collection_reason": reason,
            "latest_availability": {"availability": stock["availability"], "checked_at": checked} if checked else None,
            "current_price_cents": cents(observation["price"]) if current else None,
            **({"stock_change": stock["change"]} if stock.get("change") and active and status == "ok" else {})}


class Wishlist:
    def __init__(self, path, *, bot_id, owner_id, timezone="Europe/Prague", clock=None, web_enabled=False):
        if not re.fullmatch(r"[1-9][0-9]{0,15}", owner_id) or not bot_id or len(bot_id) > 100:
            raise ValueError("Invalid wishlist identity")
        self.bot_id, self.owner_id = bot_id, owner_id
        self.zone = ZoneInfo(timezone)
        self.clock = clock or (lambda: datetime.now(UTC))
        self.store = Store(path, bot_id=bot_id, owner_id=owner_id, timezone=timezone)
        self.store.db.create_function("valid_price", 2, valid_price, deterministic=True)
        self.web_enabled = web_enabled or self.store.db.execute(
            "SELECT 1 FROM metadata WHERE key='web_features_enabled'").fetchone() is not None
        if web_enabled:
            from scripts.wishlist_web_domain import activate
            activate(self)
        self.collection_wakeup = None

    def close(self):
        self.store.close()

    @staticmethod
    def response(request_id, code, *, committed=False, **data):
        return {"protocol_version": 1, "request_id": request_id, "code": code,
                "committed": committed, **data}

    def handle(self, envelope, context, *, in_transaction=False):
        """The W2 application can compose a command in its existing atomic transaction."""
        request_id = None
        try:
            encoded = canonical(envelope)
            if len(encoded) > 65536 or not REQUEST_VALIDATOR.is_valid(envelope):
                return self.response(None, "invalid_request")
            request_id = envelope["request_id"]
            if type(envelope["protocol_version"]) is not int:
                return self.response(request_id, "invalid_request")
            if (not isinstance(context, IngressContext) or context.bot_id != self.bot_id
                    or context.platform != "telegram" or context.user_id != self.owner_id
                    or context.chat_id != self.owner_id or context.source() != envelope["source"]
                    or context.request_id != request_id):
                return self.response(request_id, "denied")
            fingerprint = digest(envelope)
            if in_transaction and not self.store.db.in_transaction:
                raise RuntimeError("wishlist_transaction_required")
            transaction = nullcontext(self.store.db) if in_transaction else self.store.transaction()
            with transaction as db:
                previous = db.execute("SELECT * FROM receipts WHERE request_id = ? AND owner_id = ?",
                                      (request_id, self.owner_id)).fetchone()
                if previous:
                    if previous["fingerprint"] != fingerprint:
                        return self.response(request_id, "conflict")
                    return json.loads(previous["response"])
                now = self.clock()
                occurred_at = stamp(now)
                operation = envelope["command"]["operation"]
                arguments = envelope["command"]["arguments"]
                result = self._command(db, request_id, operation, arguments, now)
                if len(canonical(result)) > 65536:
                    raise ValueError("Response exceeds the domain limit")
                if result["committed"]:
                    db.execute("""INSERT INTO events
                        (owner_id, entry_id, request_id, operation, entry_version, occurred_at)
                        VALUES (?, ?, ?, ?, ?, ?)""",
                               (self.owner_id, result["entry_id"], request_id, operation,
                                result["version"], occurred_at))
                db.execute("INSERT INTO receipts VALUES (?, ?, ?, ?, ?)",
                           (request_id, self.owner_id, fingerprint, canonical(result), occurred_at))
                return result
        except (TypeError, ValueError, OverflowError, RecursionError):
            if in_transaction:
                raise
            return self.response(request_id, "invalid_request")
        except sqlite3.Error:
            if in_transaction:
                raise
            return self.response(request_id, "unavailable")

    def _entry(self, db, entry_id):
        primary = "AND o.is_primary=1" if self.store.multiple_offers else ""
        row = db.execute(f"""SELECT e.*, o.*
            FROM entries e JOIN offers o ON o.entry_id = e.entry_id AND o.owner_id = e.owner_id
            WHERE e.entry_id = ? AND e.owner_id = ? {primary}""", (entry_id, self.owner_id)).fetchone()
        if row is None:
            return None
        observation = None
        if "next_collection_at" in row.keys():
            observation = db.execute("""SELECT observed_at, price, currency, availability, conditions_verification,
                sequence=(SELECT max(sequence) FROM observations WHERE offer_id=?1) AS is_latest
                FROM observations WHERE offer_id=?1 AND valid_price(price,currency)
                ORDER BY sequence DESC LIMIT 1""", (row["offer_id"],)).fetchone()
        record = {"next_collection_at": "", "last_attempt_at": None, "collection_reason": None,
                  "last_http_status": None, "removed_at": None,
                  **{key: row[key] for key in row.keys() if key not in ("sequence", "owner_id", "is_primary", "disabled_at")}}
        availability_row = db.execute("SELECT value FROM metadata WHERE key=?",
                                      ("collection_availability:" + row["offer_id"],)).fetchone()
        stock = json.loads(availability_row[0]) if availability_row else {}
        state = "removed" if record["removed_at"] else record["state"]
        return {**record, **offer_state(record, observation, stock, state == "active", self.clock()),
                **({"web_mode": True} if self.web_enabled else {}),
                "state": state,
                "latest_observation": ({key: observation[key] for key in observation.keys() if key != "is_latest"}
                                       if observation else None),
                **({"image_url": stock["image_url"]} if stock.get("image_url") else {}),
                "reference": f"#{row['sequence']}"}

    def _result(self, db, request_id, entry_id, *, committed):
        entry = self._entry(db, entry_id)
        missing = classification(entry) if entry["state"] != "removed" else []
        return self.response(request_id, "needs_clarification" if missing else "ok",
                             committed=committed, entry_id=entry_id, version=entry["version"],
                             data={"entry": entry}, clarification=missing)

    def _command(self, db, request_id, operation, args, now):
        def reply(code, **data):
            return self.response(request_id, code, **data)
        if operation == "wishlist.add":
            host = source_host(args["url"])
            details = args.get("details", {})
            if self.web_enabled:
                details = {"purpose": "self", "purchase_mode": "once", **details}
            self._validate_details(details)
            entry_id = "wi_" + uuid4().hex
            values = [details.get(key) for key in ("label", "purpose", "purchase_mode", "recipient", "note")]
            db.execute("""INSERT INTO entries
                (entry_id, owner_id, version, state, classification, label, purpose, purchase_mode,
                 recipient, note, created_at, updated_at) VALUES (?, ?, 1, 'active', ?, ?, ?, ?, ?, ?, ?, ?)""",
                       (entry_id, self.owner_id, "complete" if self.web_enabled else "needs_details" if classification(details) else "complete",
                        *values, stamp(now), stamp(now)))
            if self.web_enabled:
                db.execute("UPDATE entries SET category=? WHERE entry_id=? AND owner_id=?",
                           (details.get("category", "uncategorized"), entry_id, self.owner_id))
            # Per-entry permission only. No global shop approval or collection happens here.
            db.execute("""INSERT INTO offers
                (offer_id, entry_id, owner_id, url, shop_host, url_sha256,
                 collection_status, collection_generation) VALUES (?, ?, ?, ?, ?, ?, 'pending', 1)""",
                       ("wo_" + uuid4().hex, entry_id, self.owner_id, args["url"], host,
                        hashlib.sha256(args["url"].encode()).hexdigest()))
            return self._result(db, request_id, entry_id, committed=True)
        if operation == "wishlist.list":
            return self._list(db, request_id, args)
        entry = self._entry(db, args["entry_id"])
        if entry is None:
            return reply("not_found")
        if operation == "wishlist.get":
            result = self._result(db, request_id, entry["entry_id"], committed=False)
            if db.execute("PRAGMA user_version").fetchone()[0] >= 5:
                result["data"]["observations"] = [dict(row) for row in db.execute(
                    """SELECT observed_at, price, currency, availability, conditions_verification FROM observations
                    WHERE offer_id=? AND valid_price(price,currency) ORDER BY sequence DESC LIMIT 10""", (entry["offer_id"],))]
            return result
        if entry["version"] != args["expected_version"]:
            return reply("conflict")
        if entry["state"] == "removed" and operation not in ("wishlist.remove", "wishlist.restore"):
            return reply("not_found")
        if self.web_enabled and operation in ("wishlist.record_purchase", "wishlist.pause", "wishlist.resume"):
            from scripts.wishlist_web_domain import lifecycle
            return lifecycle(self, db, request_id, operation, args, entry, now)
        updates = {}
        invalidate = False
        if operation == "wishlist.remove":
            if entry["state"] == "removed":
                return self._result(db, request_id, entry["entry_id"], committed=False)
            updates = {"removed_at": stamp(now)}
            db.execute("DELETE FROM clarifications WHERE entry_id=? AND owner_id=?",
                       (entry["entry_id"], self.owner_id))
            invalidate = True
        elif operation == "wishlist.restore":
            if entry["state"] != "removed":
                return reply("conflict")
            updates = {"removed_at": None}
            invalidate = True
        elif operation == "wishlist.update":
            self._validate_details(args["patch"])
            proposed = {**entry, **args["patch"]}
            missing = classification(proposed)
            if any(reason in missing for reason in ("gift_recurring", "self_recipient")):
                return reply("needs_clarification", entry_id=entry["entry_id"],
                             version=entry["version"], clarification=missing)
            updates = {**args["patch"], "classification": "needs_details" if missing else "complete"}
        elif operation == "wishlist.record_purchase":
            missing = classification(entry)
            if missing:
                return reply("needs_clarification", entry_id=entry["entry_id"],
                             version=entry["version"], clarification=missing)
            if entry["state"] == "purchased":
                return reply("conflict")
            purchased_at = instant(args["purchased_at"]) if "purchased_at" in args else now
            if purchased_at > now:
                return reply("invalid_request")
            updates = {"state": "purchased", "paused_until": None}
            if entry["purchase_mode"] == "recurring":
                updates = {"state": "paused", "paused_until": stamp(next_month(purchased_at, self.zone))}
            db.execute("""INSERT INTO purchases
                (owner_id, entry_id, request_id, purchased_at, recorded_at) VALUES (?, ?, ?, ?, ?)""",
                       (self.owner_id, entry["entry_id"], request_id, stamp(purchased_at), stamp(now)))
            invalidate = True
        elif operation == "wishlist.pause":
            if entry["state"] == "purchased" or instant(args["paused_until"]) <= now:
                return reply("invalid_request")
            updates = {"state": "paused", "paused_until": stamp(instant(args["paused_until"]))}
            invalidate = True
        elif operation == "wishlist.resume":
            if entry["state"] != "paused":
                return reply("conflict")
            updates = {"state": "active", "paused_until": None}
            invalidate = True
        if self.web_enabled and operation in ("wishlist.remove", "wishlist.restore"):
            updates["lifecycle_revision"] = entry["lifecycle_revision"] + 1
            # Remove/restore changes visibility, not the stored purchase lifecycle.
            db.execute("UPDATE purchases SET lifecycle_revision=? WHERE sequence=(SELECT MAX(sequence) FROM purchases WHERE entry_id=? AND owner_id=? AND voided_at IS NULL) AND lifecycle_revision=?",
                       (updates["lifecycle_revision"], entry["entry_id"], self.owner_id, entry["lifecycle_revision"]))
        updates.update(version=entry["version"] + 1, updated_at=stamp(now))
        # All keys are schema-limited fields or literals chosen above, never SQL from input.
        db.execute("UPDATE entries SET " + ", ".join(f"{key} = ?" for key in updates)
                   + " WHERE entry_id = ? AND owner_id = ?",
                   (*updates.values(), entry["entry_id"], self.owner_id))
        if invalidate:
            active = self._entry(db, entry["entry_id"])["state"] == "active"
            db.execute("""UPDATE offers SET collection_generation = collection_generation + 1,
                collection_status = CASE WHEN ? THEN 'pending' ELSE collection_status END,
                next_collection_at = CASE WHEN ? THEN '' ELSE next_collection_at END
                WHERE entry_id = ? AND owner_id = ?""",
                       (active, active, entry["entry_id"], self.owner_id))
        return self._result(db, request_id, entry["entry_id"], committed=True)

    @staticmethod
    def _validate_details(details):
        for key in ("label", "recipient"):
            if details.get(key) is not None and not details[key].strip():
                raise ValueError("Blank entry detail")

    def _list(self, db, request_id, args, *, project=None):
        state, purpose, limit = args.get("state", "default"), args.get("purpose"), args.get("limit", 20)
        binding = digest([self.owner_id, state, purpose, limit])[:32]
        after, ceiling = 0, db.execute("SELECT COALESCE(MAX(sequence), 0) FROM entries").fetchone()[0]
        if "cursor" in args:
            token = args["cursor"]
            try:
                payload, signature = token.split(".")
                expected = hmac.new(self.store.cursor_key, payload.encode(), hashlib.sha256).hexdigest()
                if not hmac.compare_digest(expected, signature):
                    raise ValueError("Invalid cursor")
                cursor_binding, after, ceiling = json.loads(base64.urlsafe_b64decode(payload))
                if cursor_binding != binding or type(after) is not int or type(ceiling) is not int:
                    raise ValueError("Invalid cursor binding")
            except (ValueError, TypeError, UnicodeError):
                return self.response(request_id, "invalid_request")
        where, params = ["owner_id = ?", "sequence > ?", "sequence <= ?"], [self.owner_id, after, ceiling]
        where.append("removed_at IS NOT NULL" if state == "removed" else "removed_at IS NULL")
        if state == "default":
            where.append("state IN ('active', 'paused')")
        elif state not in ("all", "removed"):
            where.append("state = ?")
            params.append(state)
        if purpose:
            where.append("purpose = ?")
            params.append(purpose)
        rows = db.execute("SELECT entry_id, sequence FROM entries WHERE " + " AND ".join(where)
                          + " ORDER BY sequence LIMIT ?", (*params, limit + 1)).fetchall()
        entries = []
        for row in rows[:limit]:
            entry = self._entry(db, row["entry_id"])
            if project:
                entry = project(db, entry)
            if entries and len(canonical(entries + [entry])) > 48000:
                break
            entries.append(entry)
        cursor = None
        if len(rows) > len(entries):
            payload = base64.urlsafe_b64encode(canonical([binding, rows[len(entries) - 1]["sequence"], ceiling]).encode()).decode()
            cursor = payload + "." + hmac.new(self.store.cursor_key, payload.encode(), hashlib.sha256).hexdigest()
        return self.response(request_id, "ok", data={
            "entries": entries, "cursor": cursor})
