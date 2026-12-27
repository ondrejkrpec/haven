"""Verified price crossings and a durable, single-owner notification queue."""

from datetime import timedelta
import json
import re
import sqlite3
from uuid import uuid4

from scripts.wishlist_domain import UNAVAILABLE_STOCK, instant, offer_state, stamp
from scripts.wishlist_money import MAX_CENTS, cents, valid_original

PAGE_SIZE = 20
AVAILABLE_STOCK = ("in_stock", "limited")
ALERT_FIELDS = "id,entry_id,observed_at,label,shop,price_cents,target_cents,previous_price_cents"


def offers(db, owner, entry_id, active, now):
    """Share the verified current price with the item detail and the watcher."""
    for row in db.execute("""SELECT o.offer_id, o.url, o.is_primary, o.collection_status, o.collection_reason, o.next_collection_at,
        o.last_attempt_at, p.observed_at, p.price, p.availability, m.value AS stock,
        p.sequence=(SELECT max(sequence) FROM observations WHERE offer_id=o.offer_id) AS is_latest
        FROM offers o
        LEFT JOIN observations p ON p.sequence=(SELECT MAX(sequence) FROM observations WHERE offer_id=o.offer_id
            AND valid_price(price,currency))
        LEFT JOIN metadata m ON m.key='collection_availability:' || o.offer_id
        WHERE o.entry_id=? AND o.owner_id=? AND o.disabled_at IS NULL
        ORDER BY o.is_primary DESC, o.offer_id""", (entry_id, owner)):
        stock = json.loads(row["stock"]) if row["stock"] else {}
        state = offer_state(row, row if row["observed_at"] else None, stock, active, now)
        status = state["collection_status"]
        latest = state["latest_availability"] or {}
        availability = latest.get("availability", "unknown")
        last_price = cents(row["price"]) if row["price"] is not None else None
        current_price = state["current_price_cents"]
        # Only the check that produced this price can explain it as a discount.
        explained = current_price is not None and stock.get("checked_at") == row["observed_at"]
        original = (cents(stock["original_price"]) if explained
                    and valid_original(stock.get("original_price"), row["price"]) else None)
        conclusive = (current_price is not None or status == "unsupported"
                      or active and status == "ok" and availability in UNAVAILABLE_STOCK)
        yield ({"id": row["offer_id"], "url": row["url"], "primary": bool(row["is_primary"]),
                "status": status, "availability": availability, "checked_at": latest.get("checked_at"),
                "last_price_at": row["observed_at"],
                "last_price_cents": last_price, "current_price_cents": current_price,
                "original_price_cents": original,
                "discount_code": stock.get("discount_code") if explained else None}, conclusive)


def target(db, owner, entry_id):
    row = db.execute("SELECT target_cents FROM price_watches WHERE owner_id=? AND entry_id=?",
                     (owner, entry_id)).fetchone()
    return row[0] if row else None


def set_target(db, owner, entry_id, value):
    if value is not None and (type(value) is not int or not 1 <= value <= MAX_CENTS):
        raise ValueError("price_watch_target")
    if value == target(db, owner, entry_id):
        return False
    if value is None:
        db.execute("DELETE FROM price_watches WHERE owner_id=? AND entry_id=?", (owner, entry_id))
    else:
        db.execute("""INSERT INTO price_watches (owner_id,entry_id,target_cents,armed) VALUES (?,?,?,1)
            ON CONFLICT(entry_id) DO UPDATE SET target_cents=excluded.target_cents,armed=1""", (owner, entry_id, value))
    return True


def observe(db, shop, candidate, now):
    """Called in the transaction that accepts a verified collection result."""
    owner, entry_id = shop["owner_id"], shop["entry_id"]
    watch = db.execute("""SELECT w.target_cents,w.armed,e.label,e.notifications_muted_until
        FROM price_watches w JOIN entries e ON e.entry_id=w.entry_id AND e.owner_id=w.owner_id
        WHERE w.entry_id=? AND w.owner_id=?""", (entry_id, owner)).fetchone()
    if watch is None:
        return
    limit = watch["target_cents"]
    prices = list(offers(db, owner, entry_id, True, now))
    current = [(offer["current_price_cents"], offer["id"]) for offer, _ in prices
               if offer["current_price_cents"] is not None]
    if not current:
        return
    if not watch["armed"]:
        if min(current)[0] > limit and all(conclusive for _, conclusive in prices):
            db.execute("UPDATE price_watches SET armed=1 WHERE owner_id=? AND entry_id=?", (owner, entry_id))
        return
    # A fresh observation must itself qualify. Cached prices, imported history
    # and failed collection attempts cannot create a crossing.
    price = next((value for value, offer_id in current if offer_id == shop["offer_id"]), None)
    muted = watch["notifications_muted_until"]
    if price is None or price > limit or (muted and instant(muted) > now):
        return
    # Collection just inserted the triggering price for this exact offer.
    previous = db.execute("""SELECT price FROM observations WHERE offer_id=? AND valid_price(price,currency)
        AND availability NOT IN (?,?) ORDER BY sequence DESC LIMIT 1 OFFSET 1""",
                          (shop["offer_id"], *UNAVAILABLE_STOCK)).fetchone()
    at = stamp(now)
    db.execute("""INSERT INTO price_alerts (owner_id,entry_id,observed_at,label,shop,price_cents,target_cents,
        previous_price_cents,telegram_after) VALUES (?,?,?,?,?,?,?,?,?)""",
               (owner, entry_id, at, watch["label"] or candidate["name"], shop["shop_host"], price, limit,
                cents(previous["price"]) if previous else None, at))
    db.execute("UPDATE price_watches SET armed=0 WHERE owner_id=? AND entry_id=?", (owner, entry_id))


def restock_enabled(db, owner, entry_id):
    return db.execute("SELECT 1 FROM restock_watches WHERE owner_id=? AND entry_id=?",
                      (owner, entry_id)).fetchone() is not None


def set_restock(db, owner, entry_id, enabled, now):
    if type(enabled) is not bool:
        raise ValueError("restock_watch_enabled")
    if enabled == restock_enabled(db, owner, entry_id):
        return False
    if enabled:
        db.execute("INSERT INTO restock_watches (owner_id,entry_id) VALUES (?,?)", (owner, entry_id))
        db.executemany("INSERT INTO restock_waiting (offer_id) VALUES (?)",
                       ((offer["id"],) for offer, _ in offers(db, owner, entry_id, True, now)
                        if offer["availability"] in UNAVAILABLE_STOCK))
    else:
        db.execute("""DELETE FROM restock_waiting WHERE offer_id IN
            (SELECT offer_id FROM offers WHERE owner_id=? AND entry_id=?)""", (owner, entry_id))
        db.execute("DELETE FROM restock_watches WHERE owner_id=? AND entry_id=?", (owner, entry_id))
    return True


def all_offers_unavailable(db, owner, entry_id):
    return db.execute("""SELECT count(*)>0 AND count(w.offer_id)=count(*)
        FROM offers o LEFT JOIN restock_waiting w ON w.offer_id=o.offer_id
        WHERE o.entry_id=? AND o.owner_id=? AND o.disabled_at IS NULL
          AND o.collection_status!='unsupported'""", (entry_id, owner)).fetchone()[0]


def observe_restock(db, shop, candidate, now):
    owner, entry_id, offer_id = shop["owner_id"], shop["entry_id"], shop["offer_id"]
    stock = candidate["availability"]
    if stock not in AVAILABLE_STOCK and stock not in UNAVAILABLE_STOCK:
        return
    watch = db.execute("""SELECT e.label,e.notifications_muted_until,w.pending
        FROM restock_watches w JOIN entries e ON e.entry_id=w.entry_id AND e.owner_id=w.owner_id
        WHERE w.entry_id=? AND w.owner_id=?""", (entry_id, owner)).fetchone()
    if watch is None:
        return
    if stock in UNAVAILABLE_STOCK:
        db.execute("INSERT INTO restock_waiting (offer_id) VALUES (?) ON CONFLICT DO NOTHING", (offer_id,))
        if watch["pending"] and all_offers_unavailable(db, owner, entry_id):
            db.execute("UPDATE restock_watches SET pending=0 WHERE entry_id=? AND owner_id=?", (entry_id, owner))
        return
    was_unavailable = all_offers_unavailable(db, owner, entry_id)
    db.execute("DELETE FROM restock_waiting WHERE offer_id=?", (offer_id,))
    if not was_unavailable and not watch["pending"]:
        return
    muted = watch["notifications_muted_until"]
    if muted and instant(muted) > now:
        db.execute("UPDATE restock_watches SET pending=1 WHERE entry_id=? AND owner_id=?", (entry_id, owner))
        return
    db.execute("UPDATE restock_watches SET pending=0 WHERE entry_id=? AND owner_id=?", (entry_id, owner))
    at = stamp(now)
    db.execute("""INSERT INTO price_alerts (owner_id,entry_id,observed_at,label,shop,kind,telegram_after)
        VALUES (?,?,?,?,?,'restock',?)""", (owner, entry_id, at, watch["label"] or candidate["name"],
                                           shop["shop_host"], at))


def notification_id(value):
    if type(value) is not int or not 0 < value <= 2**53 - 1:
        raise ValueError("notification_id")
    return value


def inbox(db, owner, args, *, restock_watch):
    if set(args) - {"before"}:
        raise ValueError("notifications_arguments")
    before = notification_id(args["before"]) if "before" in args else 2**63 - 1
    fields = ALERT_FIELDS + (",kind" if restock_watch else "")
    rows = db.execute(f"""SELECT {fields}, read_at FROM price_alerts
        WHERE owner_id=? AND id<? ORDER BY id DESC LIMIT ?""", (owner, before, PAGE_SIZE + 1)).fetchall()
    unread = db.execute("SELECT COUNT(*) FROM price_alerts WHERE owner_id=? AND read_at IS NULL", (owner,)).fetchone()[0]
    return {"alerts": [dict(row) for row in rows[:PAGE_SIZE]], "unread": unread,
            "next_before": rows[PAGE_SIZE - 1]["id"] if len(rows) > PAGE_SIZE else None}


def mark_read(db, owner, args, now):
    if set(args) != {"id"}:
        raise ValueError("notification_arguments")
    return db.execute("""UPDATE price_alerts SET read_at=coalesce(read_at,?) WHERE owner_id=? AND id=?""",
                      (stamp(now), owner, notification_id(args["id"]))).rowcount == 1


def telegram_request(domain, request):
    """Only exposed on the existing coordinator-UID ingress socket."""
    code = "invalid_request"
    response = {"protocol_version": 1}
    if not domain.web_enabled or not domain.store.price_watch:
        return {**response, "code": "denied"}
    try:
        if type(request.get("protocol_version")) is not int or request["protocol_version"] != 1:
            raise ValueError("notification_protocol")
        now, owner = domain.clock(), domain.owner_id
        with domain.store.transaction() as db:
            if request["operation"] == "notification.claim" and set(request) == {"protocol_version", "operation"}:
                at = stamp(now)
                # Telegram has no idempotency key. A lost acknowledgement or a
                # killed process is ambiguous, so don't send the same alert again.
                db.execute("""UPDATE price_alerts SET telegram_state='uncertain',telegram_attempt=NULL
                    WHERE owner_id=? AND telegram_state='sending' AND telegram_after<=?""", (owner, at))
                if db.execute("SELECT 1 FROM price_alerts WHERE owner_id=? AND telegram_state='sending'", (owner,)).fetchone():
                    return {**response, "code": "empty"}
                fields = ALERT_FIELDS + (",kind" if domain.store.restock_watch else "")
                row = db.execute(f"""SELECT {fields},telegram_after FROM price_alerts
                    WHERE owner_id=? AND telegram_state='pending' ORDER BY id LIMIT 1""", (owner,)).fetchone()
                if row is None or row["telegram_after"] > at:
                    return {**response, "code": "empty"}
                attempt = uuid4().hex
                db.execute("UPDATE price_alerts SET telegram_state='sending',telegram_after=?,telegram_attempt=? WHERE id=?",
                           (stamp(now + timedelta(seconds=60)), attempt, row["id"]))
                alert = dict(row)
                del alert["telegram_after"]
                return {**response, "code": "ok", "alert": alert, "attempt": attempt,
                        "bot_id": domain.bot_id, "owner_id": owner}
            if request["operation"] == "notification.finish" and set(request) == {
                    "protocol_version", "operation", "id", "attempt", "status", "retry_after"}:
                alert_id, attempt = notification_id(request["id"]), request["attempt"]
                state, delay = request["status"], request["retry_after"]
                if (not isinstance(attempt, str) or not re.fullmatch(r"[0-9a-f]{32}", attempt)
                        or type(delay) is not int or not (state == "pending" and 1 <= delay <= 86400
                                                         or state in ("sent", "failed", "uncertain") and delay == 0)):
                    raise ValueError("notification_result")
                updated = db.execute("""UPDATE price_alerts SET telegram_state=?,telegram_after=?,telegram_attempt=NULL
                    WHERE owner_id=? AND id=? AND telegram_state='sending' AND telegram_attempt=?""",
                    (state, stamp(now + timedelta(seconds=delay)), owner, alert_id, attempt))
                code = "ok" if updated.rowcount else "stale"
    except (KeyError, TypeError, ValueError):
        pass
    except sqlite3.Error:
        code = "unavailable"
    return {**response, "code": code}
