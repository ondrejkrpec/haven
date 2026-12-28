"""W3 durable collection admission. Only the domain service opens SQLite."""

from datetime import UTC, timedelta
import hashlib
import json
import re
import sqlite3
from uuid import uuid4

from scripts import wishlist_alza_history as alza_history
from scripts import wishlist_price_watch as price_watch
from scripts.wishlist_discovery import IDENTIFIED
from scripts.wishlist_domain import canonical, digest, instant, stamp
from scripts.wishlist_extract import AVAILABILITY, gtin_key
from scripts.wishlist_money import valid_original, valid_price
from scripts.wishlist_media import (
    DATART, DELONGHI, FLAMARO, HOMEWARE, MAGNUM, MIRONET, POTTEN, ROBOROCK, SHOPIFY, image_url,
)

DAY = 86400
RETRY_LIMIT = 3
DEFAULT_RETRY_DELAY = 15 * 60
MANUAL_PREFIX = "collection_manual:"
RETRY_PREFIX = "collection_retry:"
SHOPIFY_PREFIX = "shopify_shop:"
LEASE = 120
SHOPIFY_ADAPTER = "shopify-storefront-v1"
VILGAIN_ADAPTER = "vilgain-jsonld-v1"
KULINA_ADAPTER = "kulina-heureka-feed-v1"
POTTEN_ADAPTER = "potten-pannen-jsonld-v1"
DATART_ADAPTER = "datart-jsonld-v1"
FLAMARO_ADAPTER = "flamaro-jsonld-v1"
MAGNUM_ADAPTER = "magnum-jsonld-v1"
MIRONET_ADAPTER = "mironet-jsonld-v1"
HOMEWARE_ADAPTER = "homeware-html-v1"
DELONGHI_ADAPTER = "delonghi-jsonld-v1"
ADAPTERS = {"www.momenti.cz": "momenti-microdata-v1",
            "www.ifantazie.cz": "ifantazie-microdata-v1", "www.alza.cz": "alza-public-price-v1",
            "www.intimissimi.com": "intimissimi-public-price-v1",
            "vilgain.cz": VILGAIN_ADAPTER, "www.kulina.cz": KULINA_ADAPTER, POTTEN: POTTEN_ADAPTER,
            DATART: DATART_ADAPTER, FLAMARO: FLAMARO_ADAPTER, MAGNUM: MAGNUM_ADAPTER, MIRONET: MIRONET_ADAPTER,
            DELONGHI: DELONGHI_ADAPTER,
            **dict.fromkeys(HOMEWARE, HOMEWARE_ADAPTER), **dict.fromkeys(SHOPIFY, SHOPIFY_ADAPTER)}
JOB_KEYS = {"job_id", "attempt_id", "offer_id", "generation", "entry_version", "url_sha256", "adapter"}
REASONS = frozenset({
    "structured_offer_candidate", "unsupported_shop", "source_http_401", "source_http_403",
    "source_http_429", "source_http_error", "destination_denied", "redirect_denied",
    "network_failed", "fetch_timeout", "document_limit", "invalid_document", "unsupported_encoding",
    "unsupported_content_type", "offer_unverified", "lease_expired", "entry_changed", "source_out_of_stock",
})

OPTIONAL_FIELDS = frozenset({"offer", "image_url", "history", "gtin", "original_price", "discount_code"})


def validate_result(result, *, shop=None):
    keys = {"status", "reason", "http_status", "retry_after"}
    if (not isinstance(result, dict) or not keys <= set(result) or set(result) - keys - OPTIONAL_FIELDS
            or result["status"] not in ("ok", "blocked", "unsupported", "failed")
            or result["reason"] not in REASONS
            or (result["http_status"] is not None and (type(result["http_status"]) is not int
                                                      or not 100 <= result["http_status"] <= 599))
            or type(result["retry_after"]) is not int or not 0 <= result["retry_after"] <= 31536000):
        raise ValueError("collection_result")
    if result["status"] != "ok":
        if OPTIONAL_FIELDS & result.keys() or result["reason"] in {"structured_offer_candidate", "source_out_of_stock"}:
            raise ValueError("collection_failed_offer")
        return
    if "image_url" in result and shop is not None and not image_url(shop, result["image_url"]):
        raise ValueError("collection_image")
    if "gtin" in result and (not gtin_key(result["gtin"]) or (shop is not None and shop not in IDENTIFIED)):
        raise ValueError("collection_identity")
    offer = result.get("offer")
    has_history = "history" in result
    if (result["http_status"] != 200 or result["reason"] not in {"structured_offer_candidate", "source_out_of_stock"}
            or not isinstance(offer, dict)
            or set(offer) != {"name", "sku", "price", "currency", "availability", "conditions_verification"}
            or any(not isinstance(offer[key], str) or not 1 <= len(offer[key]) <= maximum
                   or any(ord(c) < 32 for c in offer[key])
                   for key, maximum in (("name", 200), ("sku", 100)))
            or offer["availability"] not in (alza_history.STOCK_STATES if has_history else AVAILABILITY.values())
            or offer["conditions_verification"] != "not_verified"):
        raise ValueError("collection_offer")
    if result["reason"] == "source_out_of_stock":
        if offer["price"] is not None or offer["currency"] is not None or offer["availability"] != "out_of_stock":
            raise ValueError("collection_availability")
    elif not valid_price(offer["price"], offer["currency"]):
        raise ValueError("collection_price")
    if "original_price" in result and not valid_original(result["original_price"], offer["price"]):
        raise ValueError("collection_original_price")
    if "discount_code" in result and not (has_history and alza_history.valid_discount_code(result["discount_code"])):
        raise ValueError("collection_discount_code")
    if has_history:
        alza_history.validate_series(result["history"])
        if ((shop is not None and shop != alza_history.SHOP)
                or result["history"][-1][1] != offer["price"]):
            raise ValueError("collection_history")


def pinned_variant(db, offer_id):
    # A catalog history ID verifies the requested URL independently of a merchant SKU.
    previous = db.execute("""SELECT a.sku, a.currency, a.adapter, o.shop_host
        FROM observations a JOIN offers o ON o.offer_id=a.offer_id WHERE a.offer_id=? AND a.adapter<>? AND valid_price(a.price,a.currency)
        ORDER BY a.sequence DESC LIMIT 1""", (offer_id, alza_history.ADAPTER)).fetchone()
    saved = db.execute("SELECT value FROM metadata WHERE key=?", ("collection_availability:" + offer_id,)).fetchone()
    availability = json.loads(saved[0]) if saved else {}
    sku = availability.get("sku") if (availability.get("availability") != "unknown"
                                     and availability.get("adapter") != alza_history.ADAPTER) else None
    # Migrated Roborock observations retain the previous merchant's SKU in history.
    if previous and (previous["shop_host"] != ROBOROCK or previous["adapter"] != "roborock-shopify-v1"):
        sku = previous["sku"]
    return sku, previous["currency"] if previous else None, availability


def shop_adapter(db, host):
    """A shop outside the list has an adapter once the owner has saved an offer its Shopify API verified."""
    if host in ADAPTERS:
        return ADAPTERS[host]
    if db.execute("SELECT 1 FROM metadata WHERE key=?", (SHOPIFY_PREFIX + host,)).fetchone():
        return SHOPIFY_ADAPTER
    return None


class Collection:
    def __init__(self, domain, *, alza_history_enabled=False):
        self.domain = domain
        self.adapters = ADAPTERS | ({alza_history.SHOP: alza_history.ADAPTER} if alza_history_enabled else {})

    def handle(self, request):
        try:
            if (not isinstance(request, dict) or type(request.get("protocol_version")) is not int
                    or request["protocol_version"] != 1):
                raise ValueError("collection_request")
            with self.domain.store.transaction() as db:
                if (set(request) == {"protocol_version", "operation", "claim_id"}
                        and request["operation"] == "collection.claim"
                        and isinstance(request["claim_id"], str)
                        and re.fullmatch(r"[0-9a-f]{32}", request["claim_id"])):
                    return self.claim(db, request["claim_id"])
                if (set(request) == {"protocol_version", "operation", "job", "result"}
                        and request["operation"] == "collection.complete"):
                    return self.complete(db, request["job"], request["result"])
                raise ValueError("collection_request")
        except (TypeError, ValueError, KeyError, OverflowError):
            return {"protocol_version": 1, "code": "invalid_request"}
        except sqlite3.Error:
            return {"protocol_version": 1, "code": "unavailable"}

    @staticmethod
    def job(row):
        return {key: row[key] for key in JOB_KEYS}

    @staticmethod
    def expire(db, row, now):
        db.execute("UPDATE collection_jobs SET status='expired', completed_at=? WHERE job_id=?",
                   (stamp(now), row["job_id"]))
        manual = bool(db.execute("DELETE FROM metadata WHERE key='collection_manual_job' AND value=?",
                                 (row["job_id"],)).rowcount)
        offer = db.execute("SELECT * FROM offers WHERE offer_id=? AND collection_generation=?",
                           (row["offer_id"], row["generation"])).fetchone()
        if offer is not None:
            result = {"status": "failed", "retry_after": 3600}
            status, next_at = Collection.schedule(db, offer, result, now, manual=manual)
            db.execute("""UPDATE offers SET collection_status=?, collection_reason='lease_expired',
                last_attempt_at=?, last_http_status=NULL, next_collection_at=? WHERE offer_id=?""",
                (status, row["started_at"], next_at, row["offer_id"]))

    def adopt_existing_backoffs(self, db, now):
        applied = db.execute("INSERT OR IGNORE INTO metadata VALUES ('collection_retry_policy_v2', '1')")
        if not applied.rowcount:
            return
        current = stamp(now)
        rows = db.execute("""SELECT o.*, j.result FROM offers o
            JOIN collection_jobs j ON j.offer_id=o.offer_id AND j.completed_at=o.last_attempt_at
            WHERE o.owner_id=? AND o.collection_status='blocked' AND o.last_http_status=429
            AND o.next_collection_at>?
            AND j.status='completed' AND j.result IS NOT NULL""", (self.domain.owner_id, current)).fetchall()
        for offer in rows:
            attempted = instant(offer["last_attempt_at"])
            legacy_at = stamp(attempted + timedelta(days=1))
            result = json.loads(offer["result"])
            delay = result.get("retry_after", 0) or DEFAULT_RETRY_DELAY
            if (offer["next_collection_at"] != legacy_at or delay >= DAY
                    or result.get("http_status") != 429):
                continue
            eligible = stamp(attempted + timedelta(seconds=delay))
            status, _ = self.schedule(db, offer, result, attempted)
            db.execute("UPDATE offers SET collection_status=?, next_collection_at=? WHERE offer_id=?",
                       (status, eligible, offer["offer_id"]))
            db.execute("UPDATE collection_hosts SET retry_at=? WHERE shop_host=? AND retry_at=?",
                       (eligible, offer["shop_host"], legacy_at))

    def claim(self, db, claim_id):
        now = self.domain.clock()
        current = stamp(now)
        self.adopt_existing_backoffs(db, now)
        # The authenticated scan is recorded even when there is no due offer.
        db.execute("INSERT OR REPLACE INTO metadata VALUES ('collection_last_scan', ?)", (current,))
        # Expired work cannot overwrite a later run. Retry a crashed process after an hour.
        expired = db.execute("SELECT * FROM collection_jobs WHERE status='running' AND expires_at<=?",
                             (current,)).fetchall()
        for row in expired:
            self.expire(db, row, now)
        # A repeated claim never grants another job, including after completion/expiry.
        previous = db.execute("SELECT * FROM collection_jobs WHERE claim_id=?", (claim_id,)).fetchone()
        if previous:
            if previous["status"] != "running":
                return {"protocol_version": 1, "code": "idle"}
            offer = db.execute("SELECT url FROM offers WHERE offer_id=?", (previous["offer_id"],)).fetchone()
            return {"protocol_version": 1, "code": "ok", "job": self.job(previous),
                    "url": offer["url"], "expires_at": previous["expires_at"]}
        if db.execute("SELECT 1 FROM collection_jobs WHERE status='running'").fetchone():
            return {"protocol_version": 1, "code": "idle"}
        # Resume calendar pauses without depending on a model or touching removed entries.
        paused = db.execute("""SELECT entry_id FROM entries WHERE owner_id=? AND state='paused'
            AND removed_at IS NULL AND paused_until<=? LIMIT 20""", (self.domain.owner_id, current)).fetchall()
        for row in paused:
            db.execute("""UPDATE entries SET state='active', paused_until=NULL, version=version+1,
                updated_at=? WHERE entry_id=?""", (current, row["entry_id"]))
            db.execute("""UPDATE offers SET collection_generation=collection_generation+1,
                collection_status='pending', next_collection_at='' WHERE entry_id=?""", (row["entry_id"],))
            db.execute("""INSERT INTO schedule_events (entry_id, entry_version, operation, occurred_at)
                SELECT entry_id, version, 'pause_expired', ? FROM entries WHERE entry_id=?""",
                       (current, row["entry_id"]))
        enabled = "AND o.disabled_at IS NULL" if self.domain.store.multiple_offers else ""
        row = db.execute(f"""SELECT o.*, e.version AS entry_version, m.key AS manual_key
            FROM offers o JOIN entries e ON e.entry_id=o.entry_id AND e.owner_id=o.owner_id
            LEFT JOIN metadata m ON m.key=? || o.offer_id AND m.value=CAST(o.collection_generation AS TEXT)
            WHERE e.owner_id=? AND e.state='active' AND e.removed_at IS NULL
            {enabled}
            AND (m.key IS NOT NULL OR (o.next_collection_at<=? AND NOT EXISTS (
                SELECT 1 FROM collection_hosts h WHERE h.shop_host=o.shop_host AND h.retry_at>?
            )))
            ORDER BY m.key IS NULL, o.next_collection_at, e.sequence LIMIT 1""",
            (MANUAL_PREFIX, self.domain.owner_id, current, current)).fetchone()
        if row is None:
            return {"protocol_version": 1, "code": "idle"}
        job = {"job_id": uuid4().hex, "attempt_id": uuid4().hex, "offer_id": row["offer_id"],
               "generation": row["collection_generation"], "entry_version": row["entry_version"],
               "url_sha256": row["url_sha256"], "adapter": self.adapters.get(row["shop_host"]) or shop_adapter(db, row["shop_host"]) or "unsupported"}
        expires_at = stamp(now + timedelta(seconds=LEASE))
        db.execute("""INSERT INTO collection_jobs
            (job_id, claim_id, attempt_id, offer_id, generation, entry_version, url_sha256, adapter,
             started_at, expires_at, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'running')""",
                   (job["job_id"], claim_id, job["attempt_id"], job["offer_id"], job["generation"],
                    job["entry_version"], job["url_sha256"], job["adapter"], current, expires_at))
        if row["manual_key"]:
            db.execute("DELETE FROM metadata WHERE key=?", (row["manual_key"],))
            db.execute("INSERT OR REPLACE INTO metadata VALUES ('collection_manual_job', ?)", (job["job_id"],))
        return {"protocol_version": 1, "code": "ok", "job": job, "url": row["url"], "expires_at": expires_at}

    def complete(self, db, job, result):
        if not isinstance(job, dict) or set(job) != JOB_KEYS:
            raise ValueError("collection_job")
        validate_result(result)
        row = db.execute("SELECT * FROM collection_jobs WHERE job_id=?", (job["job_id"],)).fetchone()
        if row is None or canonical(self.job(row)) != canonical(job):
            return {"protocol_version": 1, "code": "denied"}
        fingerprint = digest(result)
        if row["status"] == "completed":
            return {"protocol_version": 1, "code": "ok" if row["result_sha256"] == fingerprint else "conflict"}
        now = self.domain.clock()
        current = stamp(now)
        if row["status"] == "running" and instant(row["expires_at"]) <= now:
            self.expire(db, row, now)
            return {"protocol_version": 1, "code": "stale"}
        offer = db.execute("""SELECT o.*, e.version, e.state, e.removed_at FROM offers o
            JOIN entries e ON e.entry_id=o.entry_id AND e.owner_id=o.owner_id
            WHERE o.offer_id=? AND e.owner_id=?""", (row["offer_id"], self.domain.owner_id)).fetchone()
        if (row["status"] != "running" or offer is None
                or offer["state"] != "active" or offer["removed_at"] is not None
                or (self.domain.store.multiple_offers and offer["disabled_at"] is not None)
                or offer["version"] != row["entry_version"]
                or offer["collection_generation"] != row["generation"]
                or offer["url_sha256"] != row["url_sha256"]
                or hashlib.sha256(offer["url"].encode()).hexdigest() != row["url_sha256"]):
            if row["status"] == "running":
                db.execute("UPDATE collection_jobs SET status='discarded', completed_at=? WHERE job_id=?",
                           (current, row["job_id"]))
                db.execute("DELETE FROM metadata WHERE key='collection_manual_job' AND value=?", (row["job_id"],))
            return {"protocol_version": 1, "code": "stale"}
        self._store(db, row, offer, result, now)
        return {"protocol_version": 1, "code": "ok"}

    def accept_preview(self, db, offer_id, preview, now):
        """Save the result the owner has just seen as the first check of a new offer, in its transaction."""
        if not isinstance(preview, dict) or set(preview) != {"adapter", "result"}:
            raise ValueError("preview_result")
        offer = db.execute("""SELECT o.*, e.version FROM offers o JOIN entries e
            ON e.entry_id=o.entry_id AND e.owner_id=o.owner_id
            WHERE o.offer_id=? AND e.owner_id=?""", (offer_id, self.domain.owner_id)).fetchone()
        host, adapter, result = offer["shop_host"], preview["adapter"], preview["result"]
        validate_result(result)
        if result["status"] != "ok" or not (
                adapter == alza_history.ADAPTER if host == alza_history.SHOP and "history" in result
                else adapter is not None and adapter == ADAPTERS.get(host, SHOPIFY_ADAPTER)):
            raise ValueError("preview_result")
        if host not in ADAPTERS:
            db.execute("INSERT OR IGNORE INTO metadata VALUES (?, '1')", (SHOPIFY_PREFIX + host,))
        row = {"job_id": uuid4().hex, "offer_id": offer_id, "adapter": adapter}
        current = stamp(now)
        # The job never runs, so it cannot collide with the collector's single lease.
        db.execute("""INSERT INTO collection_jobs
            (job_id, claim_id, attempt_id, offer_id, generation, entry_version, url_sha256, adapter,
             started_at, expires_at, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'completed')""",
                   (row["job_id"], uuid4().hex, uuid4().hex, offer_id, offer["collection_generation"],
                    offer["version"], offer["url_sha256"], adapter, current, current))
        self._store(db, row, offer, result, now)
        if db.execute("SELECT collection_status FROM offers WHERE offer_id=?", (offer_id,)).fetchone()[0] != "ok":
            raise ValueError("preview_result")

    def _store(self, db, row, offer, result, now):
        fingerprint, current = digest(result), stamp(now)
        validate_result(result, shop=offer["shop_host"])
        if result["status"] == "ok":
            candidate = result["offer"]
            imported = row["adapter"] == alza_history.ADAPTER
            if row["adapter"] not in {*ADAPTERS.values(), alza_history.ADAPTER} or imported != ("history" in result):
                raise ValueError("unsupported_adapter")
            if imported:
                today = now.astimezone(UTC).date()
                if (alza_history.product(offer["url"])[0] != candidate["sku"]
                        or not (today - timedelta(days=1)).isoformat() <= result["history"][-1][0] <= today.isoformat()):
                    raise ValueError("collection_history_identity")
            pinned_sku, pinned_currency, availability = pinned_variant(db, row["offer_id"])
            key = "collection_availability:" + row["offer_id"]
            if ((not imported and pinned_sku is not None and candidate["sku"] != pinned_sku) or (
                    pinned_currency is not None and candidate["price"] is not None and candidate["currency"] != pinned_currency)):
                result = {"status": "failed", "reason": "offer_unverified", "http_status": 200, "retry_after": 0}
            else:
                if self.domain.store.offer_search:
                    db.execute("UPDATE offers SET verified_gtin=? WHERE offer_id=?",
                               (gtin_key(result.get("gtin")), row["offer_id"]))
                # Retain the last verified stock state independently of price
                # history and compactable worker payloads, in this transaction.
                if imported:
                    alza_history.save_backfill(db, row["offer_id"], result["history"], now, self.domain.zone)
                current_stock = candidate["availability"]
                prior_stock = availability.get("availability")
                stock_change = availability.get("change") if current_stock == prior_stock else None
                if current_stock != "unknown" and prior_stock not in (None, "unknown", current_stock):
                    stock_change = {"at": current, "previous": prior_stock}
                db.execute("INSERT OR REPLACE INTO metadata VALUES (?, ?)", (key, canonical({
                    "sku": candidate["sku"], "availability": current_stock, "checked_at": current,
                    **({"adapter": alza_history.ADAPTER} if imported else {}),
                    **({"change": stock_change} if stock_change else {}),
                    **{field: result[field] for field in ("image_url", "original_price", "discount_code") if field in result}})))
                if candidate["price"] is not None:
                    db.execute("""INSERT INTO observations
                    (job_id, offer_id, observed_at, adapter, price, currency, availability, name, sku, conditions_verification)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                           (row["job_id"], row["offer_id"], current, row["adapter"], candidate["price"],
                            candidate["currency"], candidate["availability"], candidate["name"], candidate["sku"],
                            candidate["conditions_verification"]))
                    db.execute("UPDATE offers SET last_observed_at=? WHERE offer_id=?", (current, row["offer_id"]))
        # Keep the submitted digest even if domain validation downgraded the observation.
        db.execute("""UPDATE collection_jobs SET status='completed', completed_at=?, result_sha256=?, result=?
            WHERE job_id=?""", (current, fingerprint, canonical(result), row["job_id"]))
        manual = bool(db.execute("DELETE FROM metadata WHERE key='collection_manual_job' AND value=?",
                                 (row["job_id"],)).rowcount)
        status, next_at = self.schedule(db, offer, result, now, manual=manual)
        db.execute("""UPDATE offers SET collection_status=?, collection_reason=?, last_http_status=?,
            last_attempt_at=?, next_collection_at=? WHERE offer_id=?""",
                   (status, result["reason"], result["http_status"], current, next_at, row["offer_id"]))
        if result["status"] == "ok" and self.domain.web_enabled and self.domain.store.price_watch:
            price_watch.observe(db, offer, result["offer"], now)
            if self.domain.store.restock_watch:
                price_watch.observe_restock(db, offer, result["offer"], now)
        if result["http_status"] == 429 or result["retry_after"]:
            retry_at = stamp(now + timedelta(seconds=result["retry_after"] or DEFAULT_RETRY_DELAY))
            db.execute("""INSERT INTO collection_hosts VALUES (?, ?) ON CONFLICT(shop_host)
                DO UPDATE SET retry_at=MAX(retry_at, excluded.retry_at)""", (offer["shop_host"], retry_at))

    @staticmethod
    def schedule(db, offer, result, now, *, manual=False):
        status = result["status"]
        key = RETRY_PREFIX + offer["offer_id"]
        generation = offer["collection_generation"]
        saved = db.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
        series = json.loads(saved[0]) if saved else {}
        attempts = series.get("retries", 0) if series.get("generation") == generation else 0
        if manual:
            if status in ("blocked", "failed"):
                # Keep an automatic retry pending without spending its budget.
                return ("pending" if offer["collection_status"] == "pending" else status), offer["next_collection_at"]
            if not attempts:
                return status, offer["next_collection_at"]
        if status in ("blocked", "failed"):
            if attempts < RETRY_LIMIT:
                db.execute("INSERT OR REPLACE INTO metadata VALUES (?, ?)", (
                    key, canonical({"generation": generation, "retries": attempts + 1})))
                return "pending", stamp(now + timedelta(seconds=result["retry_after"] or DEFAULT_RETRY_DELAY))
        db.execute("DELETE FROM metadata WHERE key=?", (key,))
        return status, stamp(now + timedelta(days=1))
