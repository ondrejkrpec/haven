"""Durable admission and results for automatic searches made by the web gateway."""

from datetime import timedelta
import json
import re
from uuid import uuid4

from scripts.wishlist_collection import pinned_variant
from scripts.wishlist_discovery import CATALOGS, IDENTIFIED, KULINA, product_link
from scripts.wishlist_domain import canonical, source_host, stamp
from scripts.wishlist_extract import AVAILABILITY, gtin_key
from scripts.wishlist_media import DATART, DELONGHI, FLAMARO, MAGNUM, POTTEN, ROBOROCK
from scripts.wishlist_money import valid_price

MAX_ATTEMPTS = 3
MAX_ALTERNATIVES = 5
INITIAL_COLLECTION_GRACE = timedelta(seconds=30)
LEASE = timedelta(seconds=60)
RETRY = timedelta(minutes=2)
TERMINAL = {"unsupported", "no_identity", "source_changed", "no_shops", "limit"}
TRANSIENT = {"retry_later", "unavailable"}
# The first Magnum Home round ran out of time in every shop, and the first Datart round skipped products whose link
# has no .html suffix. Their markers do not count.
CATALOG_ROUNDS = {DATART: "2:", MAGNUM: "2:"}


def source(db, owner, entry):
    shops = [row[0] for row in db.execute("""SELECT shop_host FROM offers
        WHERE entry_id=? AND owner_id=? AND disabled_at IS NULL""", (entry["entry_id"], owner))]
    if len(shops) > MAX_ALTERNATIVES:
        return {"status": "limit"}
    sku, _, _ = pinned_variant(db, entry["offer_id"])
    return {"url": entry["url"], "existing_shops": shops, "sku": sku, "entry_version": entry["version"]}


def enqueue(db, owner, entry, now):
    if entry["shop_host"] in IDENTIFIED:
        db.execute("""INSERT INTO offer_search_jobs (entry_id, owner_id, next_attempt_at)
            VALUES (?, ?, ?)""", (entry["entry_id"], owner, stamp(now)))


def enqueue_catalog_existing(db, owner, current, catalog):
    marker = "offer_search:catalog:" + catalog + ":" + CATALOG_ROUNDS.get(catalog, "") + owner
    if not db.execute("INSERT OR IGNORE INTO metadata VALUES (?, ?)", (marker, current)).rowcount:
        return
    # A shop without a usable search can only start one for its own links.
    shops = sorted(IDENTIFIED - {catalog}) if catalog in CATALOGS else []
    shop_slots = ",".join("?" for _ in shops)
    db.execute(f"""INSERT INTO offer_search_jobs (entry_id, owner_id, next_attempt_at)
        SELECT e.entry_id, e.owner_id, ? FROM entries e JOIN offers p
        ON p.entry_id=e.entry_id AND p.owner_id=e.owner_id AND p.is_primary=1
        WHERE e.owner_id=? AND e.state='active' AND e.removed_at IS NULL
        AND (p.shop_host=? OR (p.shop_host IN ({shop_slots}) AND p.verified_gtin IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM offers k WHERE k.entry_id=e.entry_id AND k.owner_id=e.owner_id
            AND k.shop_host=? AND k.disabled_at IS NULL)))
        ON CONFLICT(entry_id) DO UPDATE SET result=NULL, token=NULL, attempts=0, next_attempt_at=excluded.next_attempt_at
        WHERE offer_search_jobs.result IS NOT NULL""", (current, owner, catalog, *shops, catalog))


def status(db, owner, entry_id):
    row = db.execute("SELECT result FROM offer_search_jobs WHERE entry_id=? AND owner_id=?",
                     (entry_id, owner)).fetchone()
    if row is None:
        return None
    result = json.loads(row["result"]) if row["result"] else {"status": "queued"}
    for offer in result.get("offers", []):
        if not valid_price(offer["price"], "CZK"):
            offer["price"] = None
    return result


def duplicates(db, owner, args):
    if set(args) != {"url", "gtin"} or not (barcode := gtin_key(args["gtin"])):
        raise ValueError("offer_duplicate_arguments")
    shop = source_host(args["url"])
    if shop not in IDENTIFIED:
        return []
    return [dict(row) for row in db.execute("""SELECT DISTINCT e.entry_id, e.label, p.shop_host
        FROM offers m JOIN entries e ON e.entry_id=m.entry_id AND e.owner_id=m.owner_id
        JOIN offers p ON p.entry_id=e.entry_id AND p.owner_id=e.owner_id AND p.is_primary=1
        WHERE m.owner_id=? AND m.verified_gtin=? AND m.disabled_at IS NULL AND m.collection_status='ok'
        AND e.state='active' AND e.removed_at IS NULL AND NOT EXISTS (
            SELECT 1 FROM offers o WHERE o.entry_id=e.entry_id AND o.owner_id=e.owner_id
            AND o.shop_host=? AND o.disabled_at IS NULL)
        ORDER BY e.sequence DESC LIMIT 3""", (owner, barcode, shop))]


def claim(domain, db, now):
    owner, current = domain.owner_id, stamp(now)
    for catalog in (KULINA, POTTEN, DATART, FLAMARO, MAGNUM, ROBOROCK, DELONGHI):
        enqueue_catalog_existing(db, owner, current, catalog)
    if db.execute("""SELECT 1 FROM offer_search_jobs WHERE owner_id=? AND result IS NULL
        AND token IS NOT NULL AND next_attempt_at>? LIMIT 1""", (owner, current)).fetchone():
        return None
    db.execute("""UPDATE offer_search_jobs SET result=?, token=NULL
        WHERE owner_id=? AND result IS NULL AND next_attempt_at<=? AND attempts>=?""",
               (canonical({"status": "unavailable"}), owner, current, MAX_ATTEMPTS))
    job = db.execute("""SELECT j.entry_id FROM offer_search_jobs j JOIN entries e
        ON e.entry_id=j.entry_id AND e.owner_id=j.owner_id
        JOIN offers p ON p.entry_id=e.entry_id AND p.owner_id=e.owner_id AND p.is_primary=1
        WHERE j.owner_id=? AND j.result IS NULL
        AND j.next_attempt_at<=? AND e.state='active' AND e.removed_at IS NULL
        AND (p.last_attempt_at IS NOT NULL OR e.created_at<=?)
        ORDER BY j.next_attempt_at, e.sequence LIMIT 1""",
                     (owner, current, stamp(now - INITIAL_COLLECTION_GRACE))).fetchone()
    if job is None:
        return None
    entry = domain._entry(db, job["entry_id"])
    parameters = source(db, owner, entry)
    if "status" in parameters:
        save(db, owner, entry["entry_id"], parameters, now)
        return None
    token = uuid4().hex
    db.execute("""UPDATE offer_search_jobs SET token=?, entry_version=?, source_sku=?, next_attempt_at=?,
        attempts=attempts+1 WHERE entry_id=? AND owner_id=?""",
               (token, entry["version"], parameters["sku"], stamp(now + LEASE), entry["entry_id"], owner))
    return {"entry_id": entry["entry_id"], "token": token,
            "source": {key: parameters[key] for key in ("url", "existing_shops", "sku")}}


def validated_result(result, shops):
    if not isinstance(result, dict):
        raise ValueError("offer_search_result")
    state = result["status"]
    if state in TERMINAL and set(result) == {"status"}:
        return result
    if state in TRANSIENT:
        return {"status": state}
    if (state != "ready" or set(result) != {"status", "offers", "checked_shops", "total_shops"}
            or type(result["checked_shops"]) is not int or type(result["total_shops"]) is not int
            or not isinstance(result["offers"], list)
            or not 1 <= result["checked_shops"] <= result["total_shops"] == len(shops)
            or len(result["offers"]) > result["checked_shops"]):
        raise ValueError("offer_search_result")
    seen = set()
    for offer in result["offers"]:
        if (set(offer) != {"url", "name", "price", "availability"}
                or not isinstance(offer["name"], str) or not 1 <= len(offer["name"]) <= 200
                or offer["availability"] not in AVAILABILITY.values()):
            raise ValueError("offer_search_candidate")
        host = source_host(offer["url"])
        if host not in shops or host in seen or product_link(host, offer["url"]) != offer["url"]:
            raise ValueError("offer_search_candidate")
        if offer["price"] is not None and not valid_price(offer["price"], "CZK"):
            raise ValueError("offer_search_price")
        seen.add(host)
    return result


def save(db, owner, entry_id, result, now):
    db.execute("UPDATE offer_search_jobs SET result=?, token=NULL WHERE entry_id=? AND owner_id=?",
               (canonical(result | {"checked_at": stamp(now)}), entry_id, owner))


def finish(domain, db, args, now):
    if (set(args) != {"entry_id", "token", "result"} or not re.fullmatch(r"wi_[a-f0-9]{32}", args["entry_id"])
            or not re.fullmatch(r"[a-f0-9]{32}", args["token"])):
        raise ValueError("offer_search_completion")
    owner, entry_id = domain.owner_id, args["entry_id"]
    job = db.execute("""SELECT entry_version, source_sku, attempts FROM offer_search_jobs
        WHERE entry_id=? AND owner_id=? AND token=? AND next_attempt_at>? AND result IS NULL""",
                     (entry_id, owner, args["token"], stamp(now))).fetchone()
    if job is None:
        return "stale"
    entry = domain._entry(db, entry_id)
    if entry["state"] != "active":
        db.execute("DELETE FROM offer_search_jobs WHERE entry_id=? AND owner_id=?", (entry_id, owner))
        return "stale"
    parameters = source(db, owner, entry)
    if "status" in parameters:
        result = parameters
    elif job["entry_version"] != entry["version"] or job["source_sku"] != parameters["sku"]:
        result = {"status": "retry_later"}
    else:
        shops = CATALOGS - set(parameters["existing_shops"])
        result = validated_result(args["result"], shops)
    if result["status"] in TRANSIENT and job["attempts"] < MAX_ATTEMPTS:
        db.execute("""UPDATE offer_search_jobs SET token=NULL, next_attempt_at=?
            WHERE entry_id=? AND owner_id=?""", (stamp(now + RETRY), entry_id, owner))
    else:
        if result["status"] in TRANSIENT:
            result = {"status": "unavailable"}
        save(db, owner, entry_id, result, now)
    return "ok"
