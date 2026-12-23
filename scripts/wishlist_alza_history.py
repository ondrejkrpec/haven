"""Validate Alza product identities and daily prices from the historical data source."""

from datetime import UTC, date, datetime, time, timedelta
import json
import re

from scripts.wishlist_extract import amount, identity
from scripts.wishlist_money import valid_original, valid_price

ADAPTER = "alza-history-v1"
SHOP = "www.alza.cz"
SOURCE = "api.hlidacshopu.cz"
MAX_BYTES = 512 * 1024
WINDOW = 90
STOCK_OPERATION = "browser.alza_stock"
STOCK_STATES = frozenset({"unknown", "in_stock", "out_of_stock", "backorder", "preorder", "discontinued"})
CATALOG_PATH = r"/(?:[A-Za-z0-9][A-Za-z0-9_-]*/)*[A-Za-z0-9][A-Za-z0-9_-]*"
PRODUCT_ID = r"[1-9][0-9]{0,11}"


def product(url):
    host, path, query = identity(url)
    if host == SHOP:
        if not query and (match := re.fullmatch(rf"{CATALOG_PATH}-d({PRODUCT_ID})\.htm", path, re.IGNORECASE)):
            return match[1], f"https://{SHOP}{path}"
        if len(query) == 1 and query[0][0] == "dq" and re.fullmatch(PRODUCT_ID, query[0][1]) and re.fullmatch(CATALOG_PATH, path):
            return query[0][1], f"https://{SHOP}{path}?dq={query[0][1]}"
    raise ValueError("alza_history_product")


def visible_stock(labels):
    if len(labels) != 1:
        return "unknown"
    label = " ".join(labels[0].casefold().split())
    if re.fullmatch(r"skladem(?: (?:> )?[1-9][0-9]* ks)?", label):
        return "in_stock"
    if re.fullmatch(r"skladem(?: (?:> )?[1-9][0-9]* ks)? u dodavatele", label):
        return "backorder"
    return {
        "momentálně nedostupné": "out_of_stock", "není skladem": "out_of_stock",
        "vyprodáno": "out_of_stock", "na objednávku": "backorder",
        "předobjednávka": "preorder", "prodej skončil": "discontinued",
    }.get(label, "unknown")


def validate_stock(result):
    if (not isinstance(result, dict) or set(result) != {"availability", "http_status", "retry_after"}
            or not isinstance(result["availability"], str) or result["availability"] not in STOCK_STATES
            or (result["availability"] != "unknown" and result["http_status"] != 200)
            or (result["http_status"] is not None
                and (type(result["http_status"]) is not int or not 100 <= result["http_status"] <= 599))
            or type(result["retry_after"]) is not int or not 0 <= result["retry_after"] <= 31536000):
        raise ValueError("alza_stock_result")


def read_series(payload, item_id, now):
    meta = payload["metadata"]
    if not isinstance(meta, dict) or str(meta["itemId"]) != item_id or not isinstance(meta["name"], str):
        raise ValueError("alza_history_identity")
    name = " ".join(meta["name"].split())[:200]
    records = payload["data"]["currentPrice"]
    if not isinstance(records, list) or not 1 <= len(records) <= 367:
        raise ValueError("alza_history_series")
    days = {}
    previous = datetime.min.replace(tzinfo=UTC)
    today = now.date()
    for row in records:
        raw = row["x"]
        if not isinstance(raw, str) or not raw.endswith("Z"):
            raise ValueError("alza_history_timestamp")
        moment = datetime.fromisoformat(raw)
        if moment < previous or moment.date() > today:
            raise ValueError("alza_history_timestamp")
        previous = moment
        value = row["y"]
        if type(value) not in (int, float) and value is not None:
            raise ValueError("alza_history_price")
        days[moment.date()] = None if value is None else amount(str(value))
    current = days[previous.date()]
    if not name or current is None or previous.date() < today - timedelta(days=1):
        raise ValueError("alza_history_current")
    return ({"name": name, "sku": item_id, "price": current, "currency": "CZK", "availability": "unknown",
             "conditions_verification": "not_verified"},
            [[day.isoformat(), value] for day, value in days.items()
             if value is not None and day >= today - timedelta(days=WINDOW - 1)])


def stated_original(payload, price):
    """Return the shop's pre-discount price for the same day, or None if it states none."""
    rows = payload["data"].get("originalPrice")
    row = rows[-1] if isinstance(rows, list) and rows else None
    if (not isinstance(row, dict) or row.get("x") != payload["data"]["currentPrice"][-1]["x"]
            or type(row.get("y")) not in (int, float)):
        return None
    try:
        original = amount(str(row["y"]))
    except ValueError:
        return None
    return original if valid_original(original, price) else None


def validate_series(rows):
    if not isinstance(rows, list) or not 1 <= len(rows) <= WINDOW:
        raise ValueError("alza_history_series")
    previous = ""
    for row in rows:
        if not isinstance(row, list) or len(row) != 2:
            raise ValueError("alza_history_row")
        day, value = row
        if (not isinstance(day, str) or date.fromisoformat(day).isoformat() != day
                or day <= previous or not valid_price(value, "CZK")):
            raise ValueError("alza_history_row")
        previous = day


def save_backfill(db, offer_id, rows, now, zone):
    key = "collection_history:" + offer_id
    stored = db.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
    today = now.astimezone(zone).date()
    first, days = json.loads(stored[0]) if stored else (today.isoformat(), {})
    start = (today - timedelta(days=WINDOW - 1)).isoformat()
    for day, value in rows:
        if start <= day < first:
            days[day] = value
    db.execute("INSERT OR REPLACE INTO metadata VALUES (?, ?)", (key, json.dumps([first, days], sort_keys=True)))


def backfilled_prices(db, offer_id, zone):
    stored = db.execute("SELECT value FROM metadata WHERE key=?", ("collection_history:" + offer_id,)).fetchone()
    if not stored:
        return []
    from scripts.wishlist_domain import instant, stamp
    _, days = json.loads(stored[0])
    if not days:
        return []
    start = stamp(datetime.combine(date.fromisoformat(min(days)), time(), zone))
    end = stamp(datetime.combine(date.fromisoformat(max(days)) + timedelta(days=1), time(), zone))
    observed = {instant(row[0]).astimezone(zone).date().isoformat() for row in db.execute(
        "SELECT observed_at FROM observations WHERE offer_id=? AND observed_at>=? AND observed_at<? AND valid_price(price,currency)", (offer_id, start, end))}
    return [{"observed_at": stamp(datetime.combine(date.fromisoformat(day), time(), zone)), "price": value}
            for day, value in days.items() if day not in observed and valid_price(value, "CZK")]
