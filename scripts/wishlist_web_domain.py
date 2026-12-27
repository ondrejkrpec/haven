"""Owner-only web operations executed by the existing single database writer."""

import base64
import calendar
from datetime import datetime, time, timedelta
from decimal import Decimal
import hashlib
from heapq import heappush, heappushpop
import hmac
import json
import re
import sqlite3
from uuid import uuid4

from scripts import wishlist_alza_history as alza_history, wishlist_price_watch as price_watch
from scripts import wishlist_offer_search as offer_search
from scripts.wishlist_collection import SHOPIFY_ADAPTER, shop_adapter
from scripts.wishlist_contract import CATEGORIES, COMMAND_VALIDATOR
from scripts.wishlist_domain import UNAVAILABLE_STOCK, canonical, digest, instant, source_host, stamp
from scripts.wishlist_money import cents, rounded, usual_price
from scripts.wishlist_socket import PeerServer

ENTRY = re.compile(r"wi_[a-f0-9]{32}\Z")
OFFER = re.compile(r"wo_[a-f0-9]{32}\Z")
REQUEST = re.compile(r"[a-f0-9]{32}\Z")
STATISTICS_ENTRIES = 10000
STATISTICS_PURCHASES = 128000
STATISTICS_PAGE_SIZE = 20
PURCHASE_CURSOR = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2}):([1-9][0-9]{0,18})\Z")


class StatisticsLimit(ValueError):
    """Refuse an incomplete summary rather than returning a truncated total."""


def chosen_offer(offers):
    # A primary offer wins ties and supplies the historical fallback.
    return min((offer for offer in offers if offer["current_price_cents"] is not None),
               key=lambda offer: offer["current_price_cents"], default=offers[0] if offers else None)


def statistics(domain, db, args):
    """Read one owner-scoped snapshot; sum exact integer halere without SQL overflow."""
    if set(args) - {"period", "date", "filters", "purchase_cursor"}:
        raise ValueError("statistics_arguments")
    include_purchases = "purchase_cursor" in args
    cursor = args.get("purchase_cursor")
    before = None
    if cursor is not None:
        match = PURCHASE_CURSOR.fullmatch(cursor) if isinstance(cursor, str) else None
        if match is None or int(match[2]) >= 2**63:
            raise ValueError("statistics_purchase_cursor")
        before = (datetime.strptime(match[1], "%Y-%m-%d").date().isoformat(), int(match[2]))
    now = domain.clock()
    period = args.get("period", "month")
    selected = args.get("date", now.astimezone(domain.zone).date().isoformat())
    if not isinstance(selected, str) or period not in ("month", "year", "all"):
        raise ValueError("statistics_period")
    date = datetime.strptime(selected, "%Y-%m-%d").date()
    if date.isoformat() != selected or date > now.astimezone(domain.zone).date():
        raise ValueError("statistics_date")
    start, end = None, None
    if period != "all":
        start = date.replace(month=1 if period == "year" else date.month, day=1).isoformat()
        end = date.replace(month=12 if period == "year" else date.month,
                           day=31 if period == "year" else calendar.monthrange(date.year, date.month)[1]).isoformat()
    filters = {"state": "default", "category": "", "search": "", "shop": "", "mode": "", "stock": ""}
    supplied = args.get("filters", {})
    if not isinstance(supplied, dict) or set(supplied) - set(filters) or any(not isinstance(v, str) for v in supplied.values()):
        raise ValueError("statistics_filters")
    filters.update(supplied)
    if (filters["state"] not in ("default", "all", "purchased", "removed", "history")
            or filters["category"] not in ("", *CATEGORIES)
            or filters["mode"] not in ("", "once", "recurring")
            or filters["stock"] not in ("", "unknown", "in_stock", "out_of_stock", "preorder", "backorder", "limited", "discontinued")
            or len(filters["search"]) > 200 or len(filters["shop"]) > 253):
        raise ValueError("statistics_filters")
    candidates = db.execute("""SELECT entry_id FROM entries WHERE owner_id=? AND entry_id IN
        (SELECT entry_id FROM purchases WHERE owner_id=? AND voided_at IS NULL) LIMIT ?""",
                            (domain.owner_id, domain.owner_id, STATISTICS_ENTRIES + 1)).fetchall()
    if len(candidates) > STATISTICS_ENTRIES:
        raise StatisticsLimit("statistics_entries")
    matching = {}
    needle = filters["search"].strip().lower()
    for row in candidates:
        entry = domain._entry(db, row["entry_id"])
        state = entry["state"]
        expected = filters["state"]
        if (expected == "default" and state != "active"
                or expected == "all" and state == "removed"
                or expected in ("purchased", "removed") and state != expected):
            continue
        shop, availability = entry["shop_host"], "unknown"
        if state == "active" and (filters["shop"] or filters["stock"]):
            chosen = None
            if domain.store.multiple_offers:
                chosen = chosen_offer([offer for offer, _ in price_watch.offers(
                    db, domain.owner_id, entry["entry_id"], True, domain.clock())])
            if chosen:
                shop = source_host(chosen["url"])
                if chosen["status"] == "ok":
                    availability = chosen["availability"]
            elif entry["collection_status"] == "ok":
                availability = (entry["latest_availability"] or {}).get("availability", "unknown")
        if (filters["shop"] and shop != filters["shop"]
                or filters["mode"] and entry["purchase_mode"] != filters["mode"]
                or filters["stock"] and availability != filters["stock"]):
            continue
        label = entry["label"]
        if not label:
            named = db.execute("SELECT name FROM observations WHERE offer_id=? ORDER BY sequence DESC LIMIT 1", (entry["offer_id"],)).fetchone()
            label = named[0] if named else entry["shop_host"]
        if needle in label.lower():
            matching[entry["entry_id"]] = label
    groups = {category: {"count": 0, "unknown_price": 0, "unknown_reference": 0, "spending": 0, "savings": 0}
              for category in CATEGORIES if not filters["category"] or category == filters["category"]}
    page = []
    rows = db.execute("""SELECT sequence,entry_id,category,purchase_date,purchased_at,unit_price,quantity,reference_price
        FROM purchases WHERE owner_id=? AND voided_at IS NULL ORDER BY sequence LIMIT ?""",
                      (domain.owner_id, STATISTICS_PURCHASES + 1))
    for index, purchase in enumerate(rows):
        if index == STATISTICS_PURCHASES:
            raise StatisticsLimit("statistics_purchases")
        if purchase["entry_id"] not in matching or purchase["category"] not in groups:
            continue
        purchased = purchase["purchase_date"] or instant(purchase["purchased_at"]).astimezone(domain.zone).date().isoformat()
        if start and not start <= purchased <= end:
            continue
        group = groups[purchase["category"]]
        group["count"] += 1
        price, quantity, reference = purchase["unit_price"], purchase["quantity"], purchase["reference_price"]
        spending = price * quantity if price is not None else None
        savings = (reference - price) * quantity if price is not None and reference is not None else None
        if price is None:
            group["unknown_price"] += 1
        else:
            group["spending"] += spending
            if reference is None:
                group["unknown_reference"] += 1
            else:
                group["savings"] += savings
        key = (purchased, purchase["sequence"])
        if include_purchases and (before is None or key < before):
            record = (key, purchase, spending, savings)
            if len(page) <= STATISTICS_PAGE_SIZE:
                heappush(page, record)
            else:
                heappushpop(page, record)
    total = {key: sum(group[key] for group in groups.values()) for key in ("count", "unknown_price", "unknown_reference", "spending", "savings")}

    def project(group):
        # Decimal strings preserve halere beyond JavaScript's safe integer range.
        return {**group,
                "spending": str(group["spending"]) if not group["count"] or group["count"] > group["unknown_price"] else None,
                "savings": str(group["savings"]) if not group["count"] or group["count"] > group["unknown_price"] + group["unknown_reference"] else None}

    result = {"period": period, "date": selected, "start": start, "end": end, "generated_at": stamp(now),
              "total": project(total), "categories": [{"category": category, **project(group)} for category, group in groups.items()]}
    if include_purchases:
        ordered = sorted(page, reverse=True)[:STATISTICS_PAGE_SIZE]
        result["purchases"] = [
            {"id": str(key[1]), "entry_id": row["entry_id"], "label": matching[row["entry_id"]], "date": key[0],
             "category": row["category"], "quantity": row["quantity"], "unit_price": row["unit_price"],
             "reference": row["reference_price"], "spending": str(spending) if spending is not None else None,
             "savings": str(savings) if savings is not None else None}
            for key, row, spending, savings in ordered]
        result["purchase_cursor"] = ":".join(map(str, ordered[-1][0])) if len(page) > STATISTICS_PAGE_SIZE else None
    return result


def activate(domain):
    """One irreversible, receipt-independent feature migration; old data is retained."""
    with domain.store.transaction() as db:
        if db.execute("SELECT 1 FROM metadata WHERE key='web_features_enabled'").fetchone():
            return
        db.execute("""UPDATE offers SET collection_generation=collection_generation+1,
            next_collection_at=CASE WHEN entry_id IN (SELECT entry_id FROM entries WHERE state='paused')
            THEN '' ELSE next_collection_at END WHERE owner_id=?""", (domain.owner_id,))
        db.execute("""UPDATE entries SET category=CASE WHEN purpose='gift' THEN 'gifts' ELSE category END,
            notifications_muted_until=paused_until, paused_until=NULL,
            state=CASE WHEN state='paused' THEN 'active' ELSE state END,
            purchase_mode=coalesce(purchase_mode,'once'), classification='complete',
            version=version+1, lifecycle_revision=lifecycle_revision+1 WHERE owner_id=?""", (domain.owner_id,))
        db.execute("INSERT INTO metadata VALUES ('web_features_enabled', ?)", (stamp(domain.clock()),))


def imported_prices(domain, db, entry):
    if entry["shop_host"] != alza_history.SHOP:
        return []
    return [{**row, "availability": "unknown"}
            for row in alza_history.backfilled_prices(db, entry["offer_id"], domain.zone)]


def buyable(row):
    """A price published with verified unavailable stock was not a buying opportunity."""
    return row["availability"] not in UNAVAILABLE_STOCK


def price_point(row):
    return {"at": row["observed_at"], "cents": cents(row["price"]), **({} if buyable(row) else {"unavailable": True})}


def daily_prices(domain, rows):
    days = {}
    for row in rows:
        day = instant(row["observed_at"]).astimezone(domain.zone).date().isoformat()
        total, count = days.get(day, (0, 0))
        days[day] = (total + cents(row["price"]), count + 1)
    return [Decimal(total) / count for total, count in days.values()]


def stats(domain, db, entry, at, *, include_change=False):
    first = at.astimezone(domain.zone).date() - timedelta(days=89)
    cutoff = stamp(datetime.combine(first, time(), domain.zone))
    rows = db.execute("""SELECT price, observed_at, availability FROM observations
        WHERE offer_id=? AND observed_at>=? AND observed_at<=? AND valid_price(price,currency) ORDER BY observed_at, sequence LIMIT 20001""",
                      (entry["offer_id"], cutoff, stamp(at))).fetchall()
    if len(rows) > 20000:
        raise ValueError("history_limit")
    imported = imported_prices(domain, db, entry)
    if imported:
        rows = sorted([*rows, *(row for row in imported if cutoff <= row["observed_at"] <= stamp(at))],
                      key=lambda row: row["observed_at"])
    days = daily_prices(domain, rows)
    # The mean keeps every price because saved purchase references use it.
    # Buying guidance only uses prices that were not verified as sold out.
    rows = [row for row in rows if buyable(row)]
    buyable_days = daily_prices(domain, rows)
    minimum = None
    price_change = None
    previous = None
    for row in rows:
        price = cents(row["price"])
        minimum = price if minimum is None else min(minimum, price)
        if include_change and previous is not None and price != previous:
            price_change = {"at": row["observed_at"], "delta": price - previous}
        previous = price
    average = rounded(sum(days) / len(days)) if days else None
    current = entry.get("current_price_cents")
    saving = average - current if average is not None and current is not None else None
    result = {"average": average, "minimum": minimum, "current": current, "saving": saving,
            "percentage": saving / average * 100 if saving is not None and average else None,
            "measured_days": len(days),
            "usual": usual_price(buyable_days), "usual_days": len(buyable_days)}
    if include_change and rows and current is not None:
        # A price immediately preceding the window can establish its first transition.
        if price_change is None:
            older = db.execute("""SELECT price, observed_at FROM observations WHERE offer_id=? AND observed_at<? AND valid_price(price,currency)
                AND availability NOT IN (?,?) ORDER BY observed_at DESC, sequence DESC LIMIT 1""",
                               (entry["offer_id"], cutoff, *UNAVAILABLE_STOCK)).fetchone()
            preceding = [row for row in imported if row["observed_at"] < cutoff]
            if older:
                preceding.append(older)
            older = max(preceding, key=lambda row: row["observed_at"], default=None)
            if older or len(rows) > 1:
                price_change = {"at": rows[0]["observed_at"], "delta": previous - cents(older["price"]) if older else 0}
        result["price_change"] = price_change
    return result


def purchase_values(domain, db, entry, args, now, *, require_price=False):
    date = args.get("purchase_date", instant(args["purchased_at"]).astimezone(domain.zone).date().isoformat()
                    if "purchased_at" in args else now.astimezone(domain.zone).date().isoformat())
    parsed = datetime.strptime(date, "%Y-%m-%d").date()
    if parsed.isoformat() != date or parsed > now.astimezone(domain.zone).date():
        raise ValueError("purchase_date")
    if "purchased_at" in args and instant(args["purchased_at"]) > now:
        raise ValueError("purchase_time")
    quantity = args.get("quantity", 1)
    if type(quantity) is not int or not 1 <= quantity <= 9999:
        raise ValueError("purchase_quantity")
    price = cents(args["unit_price"]) if "unit_price" in args else None
    if price is None and require_price:
        raise ValueError("purchase_price")
    at = min(now, datetime.combine(parsed + timedelta(days=1), time(), domain.zone) - timedelta(microseconds=1))
    return {"date": date, "quantity": quantity, "price": price, "reference": stats(domain, db, entry, at)["average"]}


def purchase_deadline(zone, day, purchased_at):
    # A date-only backfill has no clock time. Use local noon, also on corrections.
    local = instant(purchased_at).astimezone(zone)
    if day and local.date().isoformat() != day:
        local = datetime.combine(datetime.fromisoformat(day).date(), time(12), zone)
    return stamp(local + timedelta(days=30))


def purchase_window(db, owner, entry_id):
    """Only purchases after the last explicit decision may change this mute.

    Event order distinguishes same-instant writes, including Telegram commands.
    Removing and restoring an entry does not start a new window.
    """
    return db.execute("""SELECT p.sequence, p.purchase_date, p.purchased_at, p.previous_muted_until
        FROM purchases p JOIN events e ON e.request_id=p.request_id
        WHERE p.owner_id=? AND p.entry_id=? AND p.voided_at IS NULL AND p.previous_state IS NOT NULL
          AND e.sequence > (SELECT coalesce(MAX(sequence),0) FROM events
              WHERE owner_id=? AND entry_id=? AND operation IN ('wishlist.pause','wishlist.resume','web.unmute'))
        ORDER BY p.sequence""", (owner, entry_id, owner, entry_id)).fetchall()


def window_deadline(zone, purchases):
    # The first purchase retains any explicit pause already in force.
    baseline = purchases[0]["previous_muted_until"]
    latest = max(purchase_deadline(zone, row["purchase_date"], row["purchased_at"]) for row in purchases)
    return max(baseline or "", latest)


def lifecycle(domain, db, request_id, operation, args, entry, now):
    if entry["state"] == "purchased":
        return domain.response(request_id, "conflict")
    if operation == "wishlist.record_purchase":
        values = purchase_values(domain, db, entry, args, now)
        state = "purchased" if entry["purchase_mode"] == "once" else "active"
        muted = None
        if state == "active":
            deadline = purchase_deadline(domain.zone, values["date"], args.get("purchased_at", stamp(now)))
            muted = max(entry["notifications_muted_until"] or "", deadline)
        db.execute("""INSERT INTO purchases (owner_id,entry_id,request_id,purchased_at,recorded_at,
            unit_price,quantity,purchase_date,reference_price,previous_state,previous_muted_until,lifecycle_revision,category)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""", (domain.owner_id, entry["entry_id"], request_id,
            args.get("purchased_at", stamp(now)), stamp(now), values["price"], values["quantity"], values["date"],
            values["reference"], entry["state"], entry["notifications_muted_until"], entry["lifecycle_revision"] + 1, entry["category"]))
    elif operation == "wishlist.pause":
        if instant(args["paused_until"]) <= now:
            raise ValueError("pause_date")
        state, muted = "active", stamp(instant(args["paused_until"]))
    else:
        if not entry["notifications_muted_until"]:
            return domain.response(request_id, "conflict")
        state, muted = "active", None
    db.execute("""UPDATE entries SET state=?, paused_until=NULL, notifications_muted_until=?,
        lifecycle_revision=lifecycle_revision+1,version=version+1,updated_at=?
        WHERE entry_id=? AND owner_id=?""", (state, muted, stamp(now), entry["entry_id"], domain.owner_id))
    if state == "purchased":
        db.execute("UPDATE offers SET collection_generation=collection_generation+1 WHERE entry_id=? AND owner_id=?",
                   (entry["entry_id"], domain.owner_id))
    return domain._result(db, request_id, entry["entry_id"], committed=True)


class WebApplication:
    def __init__(self, domain):
        self.domain = domain

    def project(self, db, entry):
        keys = ("entry_id", "version", "label", "url", "category", "purchase_mode", "note", "state", "removed_at",
                "created_at", "updated_at", "notifications_muted_until", "latest_observation", "latest_availability",
                "collection_status", "collection_reason", "last_attempt_at", "next_collection_at")
        projected = {key: entry[key] for key in keys}
        if not projected["label"]:
            named = db.execute("SELECT name FROM observations WHERE offer_id=? ORDER BY sequence DESC LIMIT 1", (entry["offer_id"],)).fetchone()
            if named:
                projected["label"] = named[0]
        return {**projected, "stock_change": entry.get("stock_change"),
                **({"image": "/wishlist/api/image/i/" + entry["entry_id"][3:]} if entry.get("image_url") else {}),
                "stats90": stats(self.domain, db, entry, self.domain.clock(), include_change=True)}

    def offers(self, db, entry):
        offers = [offer for offer, _ in price_watch.offers(
            db, self.domain.owner_id, entry["entry_id"], entry["state"] == "active", self.domain.clock())]
        current = [offer for offer in offers if offer["current_price_cents"] is not None]
        lowest = min(current, key=lambda offer: offer["current_price_cents"]) if len(current) >= 2 else None
        return {"offers": offers, "lowest_offer_id": lowest["id"] if lowest else None}

    def overview_offer(self, db, entry, offers=None):
        if not self.domain.store.multiple_offers or entry["state"] != "active":
            return {}
        if offers is None:
            offers = self.offers(db, entry)["offers"]
        chosen = chosen_offer(offers)
        if not chosen:
            return {}
        summary = {key: chosen[key] for key in ("primary", "availability", "status", "checked_at",
                                                "current_price_cents", "last_price_cents", "last_price_at",
                                                "original_price_cents", "discount_code")}
        if not chosen["primary"]:
            summary["url"] = chosen["url"]
            source = {"offer_id": chosen["id"], "shop_host": source_host(chosen["url"]),
                      "current_price_cents": chosen["current_price_cents"]}
            measured = stats(self.domain, db, source, self.domain.clock(), include_change=True)
            summary.update(price_change=measured.get("price_change"),
                           usual_price_cents=measured["usual"], usual_days=measured["usual_days"])
            stock = db.execute("SELECT value FROM metadata WHERE key=?",
                               ("collection_availability:" + chosen["id"],)).fetchone()
            if stock:
                details = json.loads(stock[0])
                if details.get("checked_at") == chosen["checked_at"]:
                    summary["stock_change"] = details.get("change")
        return {"overview_offer": summary}

    def project_overview(self, db, entry):
        return {**self.project(db, entry), **self.overview_offer(db, entry)}

    def cursor(self, kind, entry_id, after, ceiling):
        payload = base64.urlsafe_b64encode(canonical([kind, self.domain.owner_id, entry_id, after, ceiling]).encode()).decode()
        return payload + "." + hmac.new(self.domain.store.cursor_key, payload.encode(), hashlib.sha256).hexdigest()

    def page(self, db, kind, entry, args):
        offer_id = args.get("offer_id")
        source = entry
        if offer_id is not None:
            if not self.domain.store.multiple_offers or not isinstance(offer_id, str) or not OFFER.fullmatch(offer_id):
                raise ValueError("offer")
            source = db.execute("""SELECT offer_id, shop_host FROM offers
                WHERE offer_id=? AND entry_id=? AND owner_id=? AND disabled_at IS NULL""",
                                (offer_id, entry["entry_id"], self.domain.owner_id)).fetchone()
            if source is None:
                raise ValueError("offer")
        target = offer_id if offer_id is not None else entry["entry_id"]
        table = "observations" if kind == "history" else "purchases"
        field, value = ("offer_id", source["offer_id"]) if kind == "history" else ("entry_id", entry["entry_id"])
        after = 0
        ceiling = db.execute(f"SELECT coalesce(MAX(sequence),0) FROM {table} WHERE {field}=?", (value,)).fetchone()[0]
        if "cursor" in args:
            payload, signature = args["cursor"].split(".")
            expected = hmac.new(self.domain.store.cursor_key, payload.encode(), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(expected, signature):
                raise ValueError("cursor")
            binding, owner, cursor_target, after, ceiling = json.loads(base64.urlsafe_b64decode(payload))
            if (binding, owner, cursor_target) != (kind, self.domain.owner_id, target) or any(type(v) is not int or v < 0 for v in (after, ceiling)):
                raise ValueError("cursor")
        valid = "AND valid_price(price,currency)" if kind == "history" else ""
        rows = db.execute(f"SELECT * FROM {table} WHERE {field}=? AND sequence>? AND sequence<=? {valid} ORDER BY sequence LIMIT 129",
                          (value, after, ceiling)).fetchall()
        data = ([price_point(row)
                 for row in imported_prices(self.domain, db, source)] if kind == "history" and "cursor" not in args else [])
        for row in rows[:128]:
            if kind == "history":
                data.append(price_point(row))
            else:
                data.append({"id": row["sequence"], "unitCents": row["unit_price"], "quantity": row["quantity"],
                             "date": row["purchase_date"] or instant(row["purchased_at"]).astimezone(self.domain.zone).date().isoformat(),
                             "reference": row["reference_price"], "category": row["category"],
                             "voidedAt": row["voided_at"], "correctedAt": row["corrected_at"],
                             "canVoid": row["previous_state"] is not None and row["lifecycle_revision"] == entry["lifecycle_revision"]})
        cursor = self.cursor(kind, target, rows[127]["sequence"], ceiling) if len(rows) > 128 else None
        return {kind: data, "cursor": cursor}

    def handle(self, request):
        request_id = None
        try:
            if (not self.domain.web_enabled or not isinstance(request, dict)
                    or set(request) != {"protocol_version", "operation", "arguments", "request_id"}
                    or type(request["protocol_version"]) is not int or request["protocol_version"] != 1
                    or not isinstance(request["request_id"], str) or not REQUEST.fullmatch(request["request_id"])
                    or not isinstance(request["operation"], str) or not request["operation"].startswith("web.")
                    or not isinstance(request["arguments"], dict)):
                raise ValueError("web_request")
            request_id = digest(["web", self.domain.owner_id, request["request_id"]])
            operation, args = request["operation"][4:], request["arguments"]
            # The gateway attaches the result behind the preview. It is evidence, not part of the owner's command.
            priced = operation in ("add", "add_offer") and "initial" in args
            if priced:
                args = dict(args)
                initial = args.pop("initial")
            read = operation in ("list", "get", "history", "purchases", "statistics", "photo", "notifications", "offer_search_source")
            with self.domain.store.transaction() as db:
                if read:
                    return self.read(db, request_id, operation, args)
                if self.domain.store.offer_search:
                    if operation == "claim_offer_search" and not args:
                        job = offer_search.claim(self.domain, db, self.domain.clock())
                        return self.domain.response(request_id, "ok" if job else "idle", data=job)
                    if operation == "finish_offer_search":
                        return self.domain.response(request_id, offer_search.finish(self.domain, db, args, self.domain.clock()))
                    if operation == "duplicate_offer":
                        return self.domain.response(request_id, "ok", data={
                            "entries": offer_search.duplicates(db, self.domain.owner_id, args)})
                if operation == "read_notification" and self.domain.store.price_watch:
                    marked = price_watch.mark_read(db, self.domain.owner_id, args, self.domain.clock())
                    return self.domain.response(request_id, "ok" if marked else "not_found")
                previous = db.execute("SELECT * FROM receipts WHERE request_id=? AND owner_id=?", (request_id, self.domain.owner_id)).fetchone()
                fingerprint = digest({"operation": operation, "arguments": args})
                if previous:
                    return json.loads(previous["response"]) if previous["fingerprint"] == fingerprint else self.domain.response(request_id, "conflict")
                if priced and initial is None:
                    return self.domain.response(request_id, "price_required")
                adapter = initial.get("adapter") if priced and isinstance(initial, dict) else None
                result = self.change(db, request_id, operation, args, adapter=adapter)
                if priced and result["committed"]:
                    self.save_preview(db, result, initial)
                if result["committed"]:
                    db.execute("""INSERT INTO events (owner_id,entry_id,request_id,operation,entry_version,occurred_at)
                        VALUES (?,?,?,?,?,?)""", (self.domain.owner_id, result["entry_id"], request_id, "web." + operation,
                        result["version"], stamp(self.domain.clock())))
                db.execute("INSERT INTO receipts VALUES (?,?,?,?,?)", (request_id, self.domain.owner_id, fingerprint, canonical(result), stamp(self.domain.clock())))
                if len(canonical(result).encode()) > 65536:
                    raise ValueError("response_size")
            if result["committed"] and self.domain.collection_wakeup:
                self.domain.collection_wakeup()
            return result
        except StatisticsLimit:
            return self.domain.response(request_id, "unavailable")
        except (ValueError, TypeError, KeyError, OverflowError):
            return self.domain.response(request_id, "invalid_request")
        except sqlite3.Error:
            return self.domain.response(request_id, "unavailable")

    def read(self, db, request_id, operation, args):
        if operation == "notifications" and self.domain.store.price_watch:
            data = price_watch.inbox(db, self.domain.owner_id, args, restock_watch=self.domain.store.restock_watch)
            return self.domain.response(request_id, "ok", data=data)
        if operation == "statistics":
            return self.domain.response(request_id, "ok", data=statistics(self.domain, db, args))
        if operation == "offer_search_source":
            if set(args) != {"entry_id"} or not ENTRY.fullmatch(args["entry_id"]):
                raise ValueError("offer_search_entry")
            entry = self.domain._entry(db, args["entry_id"])
            if entry is None or entry["state"] != "active" or not self.domain.store.multiple_offers:
                return self.domain.response(request_id, "not_found")
            return self.offer_search_source(db, request_id, entry)
        if operation == "list":
            if not COMMAND_VALIDATOR.is_valid({"operation": "wishlist.list", "arguments": args}) or args.get("limit", 15) > 20:
                raise ValueError("list")
            return self.domain._list(db, request_id, {"limit": 15, **args}, project=self.project_overview)
        allowed = {"entry_id", "cursor", "offer_id"} if operation == "history" else {"entry_id", "cursor"}
        if set(args) - allowed or not ENTRY.fullmatch(args.get("entry_id", "")):
            raise ValueError("entry")
        if "offer_id" in args and args["offer_id"] is None:
            raise ValueError("offer")
        if "cursor" in args and (operation in ("get", "photo") or not isinstance(args["cursor"], str) or len(args["cursor"]) > 512):
            raise ValueError("cursor")
        entry = self.domain._entry(db, args["entry_id"])
        if entry is None:
            return self.domain.response(request_id, "not_found")
        if operation == "photo":
            if not entry.get("image_url"):
                return self.domain.response(request_id, "not_found")
            data = {"shop": entry["shop_host"], "url": entry["image_url"]}
        elif operation == "get":
            projected = self.project(db, entry)
            if self.domain.store.multiple_offers:
                offers = self.offers(db, entry)
                projected.update(offers)
                projected.update(self.overview_offer(db, entry, offers["offers"]))
            if self.domain.store.price_watch:
                projected["price_watch_target_cents"] = price_watch.target(db, self.domain.owner_id, entry["entry_id"])
            if self.domain.store.restock_watch:
                projected["restock_watch_enabled"] = price_watch.restock_enabled(db, self.domain.owner_id, entry["entry_id"])
            if self.domain.store.offer_search and entry["state"] == "active":
                result = offer_search.status(db, self.domain.owner_id, entry["entry_id"])
                if result is not None:
                    projected["automatic_offers"] = result
            data = {"entry": projected}
        else:
            data = self.page(db, operation, entry, args)
        return self.domain.response(request_id, "ok", data=data)

    def offer_search_source(self, db, request_id, entry):
        return self.domain.response(request_id, "ok", data=offer_search.source(db, self.domain.owner_id, entry))

    def change(self, db, request_id, operation, args, *, adapter=None):
        mapping = {"add": "add", "update": "update", "purchase": "record_purchase", "remove": "remove", "restore": "restore", "unmute": "resume"}
        if operation in mapping:
            command = {"operation": "wishlist." + mapping[operation], "arguments": args}
            if not COMMAND_VALIDATOR.is_valid(command):
                raise ValueError("command")
            if operation == "purchase" and "unit_price" not in args:
                raise ValueError("price_required")
            if operation in ("add", "update"):
                fields = args.get("details", {}) if operation == "add" else args["patch"]
                if set(fields) - {"label", "category", "purchase_mode", "note"}:
                    raise ValueError("legacy_fields")
            now = self.domain.clock()
            result = self.domain._command(db, request_id, command["operation"], args, now)
            if operation == "add" and result["committed"] and self.domain.store.offer_search:
                offer_search.enqueue(db, self.domain.owner_id, result["data"]["entry"], now)
        else:
            allowed = {"refresh": set(), "correct_purchase": {"purchase_id", "unit_price", "quantity", "purchase_date"},
                       "void_purchase": {"purchase_id"}, "set_price_watch": {"target_cents"},
                       "set_restock_watch": {"enabled"},
                       "add_offer": {"url", "same_variant"}, "remove_offer": {"offer_id"}}
            if operation not in allowed or set(args) - {"entry_id", "expected_version"} - allowed[operation]:
                raise ValueError("operation")
            if not ENTRY.fullmatch(args.get("entry_id", "")) or type(args.get("expected_version")) is not int:
                raise ValueError("entry_version")
            entry = self.domain._entry(db, args["entry_id"])
            if entry is None or entry["removed_at"]:
                return self.domain.response(request_id, "not_found")
            if entry["version"] != args["expected_version"]:
                return self.domain.response(request_id, "conflict")
            if operation in ("set_price_watch", "set_restock_watch"):
                if entry["state"] != "active":
                    raise ValueError("watch_entry")
                owner, entry_id = self.domain.owner_id, entry["entry_id"]
                now = self.domain.clock()
                if operation == "set_price_watch" and self.domain.store.price_watch:
                    changed = price_watch.set_target(db, owner, entry_id, args["target_cents"])
                    data = {"price_watch_target_cents": args["target_cents"]}
                elif operation == "set_restock_watch" and self.domain.store.restock_watch:
                    changed = price_watch.set_restock(db, owner, entry_id, args["enabled"], now)
                    data = {"restock_watch_enabled": args["enabled"]}
                else:
                    raise ValueError("watch_disabled")
                version = entry["version"]
                if changed:
                    db.execute("UPDATE entries SET version=version+1,updated_at=? WHERE owner_id=? AND entry_id=?",
                               (stamp(now), owner, entry_id))
                    version += 1
                return self.domain.response(request_id, "ok", committed=changed, entry_id=entry_id, version=version,
                                            data=data)
            if operation == "refresh":
                return self.refresh(db, request_id, entry)
            if operation in ("add_offer", "remove_offer"):
                return self.change_offer(db, request_id, operation, args, entry, adapter=adapter)
            result = self.purchase_change(db, request_id, operation, args, entry)
        if result.get("data", {}).get("entry"):
            result["data"]["entry"] = self.project(db, result["data"]["entry"])
        return result

    def save_preview(self, db, result, initial):
        from scripts.wishlist_collection import Collection

        offer_id = result["data"].get("offer_id") or self.domain._entry(db, result["entry_id"])["offer_id"]
        Collection(self.domain).accept_preview(db, offer_id, initial, self.domain.clock())
        if "entry" in result["data"]:
            result["data"]["entry"] = self.project(db, self.domain._entry(db, result["entry_id"]))

    def change_offer(self, db, request_id, operation, args, entry, *, adapter=None):
        if not self.domain.store.multiple_offers or entry["state"] != "active":
            return self.domain.response(request_id, "conflict")
        now = stamp(self.domain.clock())
        scope = (entry["entry_id"], self.domain.owner_id)
        if operation == "add_offer":
            url = args.get("url")
            if args.get("same_variant") is not True or not isinstance(url, str) or not 1 <= len(url) <= 4096:
                raise ValueError("offer_url")
            host = source_host(url)
            if shop_adapter(db, host) is None and adapter != SHOPIFY_ADAPTER:
                return self.domain.response(request_id, "offer_unsupported")
            active = db.execute("""SELECT shop_host FROM offers WHERE entry_id=? AND owner_id=?
                AND disabled_at IS NULL""", scope).fetchall()
            if any(row["shop_host"] == host for row in active):
                return self.domain.response(request_id, "offer_exists")
            if len(active) > offer_search.MAX_ALTERNATIVES:
                return self.domain.response(request_id, "offer_limit")
            fingerprint = hashlib.sha256(url.encode()).hexdigest()
            row = db.execute("""SELECT offer_id FROM offers WHERE entry_id=? AND owner_id=? AND url_sha256=?
                AND is_primary=0 AND disabled_at IS NOT NULL""", (*scope, fingerprint)).fetchone()
            if row:
                offer_id = row["offer_id"]
                db.execute("""UPDATE offers SET disabled_at=NULL, collection_status='pending',
                    collection_generation=collection_generation+1, next_collection_at='' WHERE offer_id=?""", (offer_id,))
            else:
                offer_id = "wo_" + uuid4().hex
                db.execute("""INSERT INTO offers (offer_id, entry_id, owner_id, url, shop_host, url_sha256,
                    collection_status, collection_generation, is_primary)
                    VALUES (?, ?, ?, ?, ?, ?, 'pending', 1, 0)""", (offer_id, *scope, url, host, fingerprint))
        else:
            offer_id = args.get("offer_id")
            if not isinstance(offer_id, str) or not OFFER.fullmatch(offer_id):
                raise ValueError("offer_id")
            removed = db.execute("""UPDATE offers SET disabled_at=?, collection_generation=collection_generation+1
                WHERE offer_id=? AND entry_id=? AND owner_id=? AND is_primary=0 AND disabled_at IS NULL""",
                                 (now, offer_id, *scope))
            if not removed.rowcount:
                return self.domain.response(request_id, "not_found")
            if self.domain.store.restock_watch:
                db.execute("DELETE FROM restock_waiting WHERE offer_id=?", (offer_id,))
        db.execute("UPDATE entries SET version=version+1, updated_at=? WHERE entry_id=? AND owner_id=?", (now, *scope))
        return self.domain.response(request_id, "ok", committed=True, entry_id=entry["entry_id"],
                                    version=entry["version"] + 1, data={"offer_id": offer_id})

    def refresh(self, db, request_id, entry):
        if entry["state"] != "active":
            return self.domain.response(request_id, "conflict")
        now = self.domain.clock()
        from scripts.wishlist_collection import MANUAL_PREFIX

        if db.execute("SELECT 1 FROM collection_jobs WHERE offer_id=? AND status='running'", (entry["offer_id"],)).fetchone():
            return self.domain.response(request_id, "ok", data={"refresh_status": "running"})
        queued = db.execute("""INSERT INTO metadata (key,value)
            SELECT ?,CAST(collection_generation AS TEXT) FROM offers WHERE offer_id=?
            ON CONFLICT(key) DO UPDATE SET value=excluded.value WHERE value<>excluded.value""",
            (MANUAL_PREFIX + entry["offer_id"], entry["offer_id"]))
        if not queued.rowcount:
            return self.domain.response(request_id, "ok", data={"refresh_status": "queued"})
        db.execute("UPDATE entries SET version=version+1, updated_at=? WHERE entry_id=? AND owner_id=?",
                   (stamp(now), entry["entry_id"], self.domain.owner_id))
        result = self.domain._result(db, request_id, entry["entry_id"], committed=True)
        result["data"] = {"refresh_status": "queued"}
        return result

    def purchase_change(self, db, request_id, operation, args, entry):
        purchase_id = args.get("purchase_id")
        if type(purchase_id) is not int or purchase_id < 1:
            raise ValueError("purchase_id")
        row = db.execute("SELECT * FROM purchases WHERE sequence=? AND owner_id=? AND entry_id=?",
                         (purchase_id, self.domain.owner_id, entry["entry_id"])).fetchone()
        if row is None:
            return self.domain.response(request_id, "not_found")
        if row["voided_at"]:
            return self.domain.response(request_id, "conflict")
        now = self.domain.clock()
        if operation == "correct_purchase":
            values = purchase_values(self.domain, db, entry, args, now, require_price=True)
            reference = row["reference_price"] if values["date"] == row["purchase_date"] else values["reference"]
            db.execute("""UPDATE purchases SET unit_price=?,quantity=?,purchase_date=?,reference_price=?,corrected_at=?
                WHERE sequence=?""", (values["price"], values["quantity"], values["date"], reference, stamp(now), purchase_id))
            if (values["date"] != row["purchase_date"] and entry["state"] == "active"
                    and entry["purchase_mode"] == "recurring"):
                purchases = purchase_window(db, self.domain.owner_id, entry["entry_id"])
                if any(purchase["sequence"] == purchase_id for purchase in purchases):
                    db.execute("UPDATE entries SET notifications_muted_until=? WHERE entry_id=? AND owner_id=?",
                               (window_deadline(self.domain.zone, purchases), entry["entry_id"], self.domain.owner_id))
        else:
            if row["previous_state"] is None or row["lifecycle_revision"] != entry["lifecycle_revision"]:
                return self.domain.response(request_id, "conflict")
            purchases = purchase_window(db, self.domain.owner_id, entry["entry_id"])
            if not purchases or purchases[-1]["sequence"] != purchase_id:
                return self.domain.response(request_id, "conflict")
            purchases.pop()
            muted = window_deadline(self.domain.zone, purchases) if purchases else row["previous_muted_until"]
            db.execute("UPDATE purchases SET voided_at=? WHERE sequence=?", (stamp(now), purchase_id))
            db.execute("""UPDATE entries SET state=?,paused_until=NULL,notifications_muted_until=?,lifecycle_revision=lifecycle_revision+1
                WHERE entry_id=? AND owner_id=?""", (row["previous_state"], muted, entry["entry_id"], self.domain.owner_id))
            if purchases:
                db.execute("UPDATE purchases SET lifecycle_revision=? WHERE sequence=?",
                           (entry["lifecycle_revision"] + 1, purchases[-1]["sequence"]))
            db.execute("UPDATE offers SET collection_generation=collection_generation+1, next_collection_at='' WHERE entry_id=? AND owner_id=?",
                       (entry["entry_id"], self.domain.owner_id))
        db.execute("UPDATE entries SET version=version+1,updated_at=? WHERE entry_id=? AND owner_id=?",
                   (stamp(now), entry["entry_id"], self.domain.owner_id))
        return self.domain._result(db, request_id, entry["entry_id"], committed=True)


class WebServer(PeerServer):
    def __init__(self, domain, path, **kwargs):
        self.application = WebApplication(domain)
        super().__init__(path, **kwargs)

    async def respond(self, request):
        return self.application.handle(request)
