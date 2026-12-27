"""Validate Alza product identities, current offers and daily prices from the historical data source."""

from datetime import UTC, date, datetime, time, timedelta
import json
import re

from scripts.wishlist_extract import amount, identity
from scripts.wishlist_money import cents, valid_original, valid_price

ADAPTER = "alza-history-v1"
SHOP = "www.alza.cz"
SOURCE = "api.hlidacshopu.cz"
# Alza has no public customer API. This is the endpoint of its Android app, which answers only the app's User-Agent.
APP_HEADERS = {"User-Agent": "okhttp/4.12.0;unknown/Generic_Android-x86_64;13;en_GB;2025.17.0;436;0;cz.alza.eshop",
               "Accept-Language": "cs-CZ", "Content-Type": "application/json; charset=utf-8"}
COUPON_PRICE = 3
MEMBER_PRICE = 4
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
    if re.fullmatch(r"(?:skladem(?: (?:> )?[1-9][0-9]* ks)? u dodavatele|na cestě(?: (?:> )?[1-9][0-9]* ks)?)", label):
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


def shown_price(value):
    """Read a whole displayed CZK amount, such as "36 999 Kč" or "314,-"."""
    match = re.fullmatch(r"([0-9]{1,3}(?: [0-9]{3})+|[0-9]+)(?:,([0-9]{2})|,-)?(?: ?Kč)?",
                         " ".join(value.split())) if isinstance(value, str) else None
    if not match:
        raise ValueError("alza_price")
    return amount(match[1].replace(" ", "") + "." + (match[2] or "00"))


def valid_discount_code(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{1,39}", value) is not None


def promoted_price(product):
    """Return the lowest AlzaPlus+ or public coupon price with the code it needs, or None for an unknown form."""
    details = product.get("priceInfoV3")
    promotions = details.get("promoPrices") if isinstance(details, dict) else None
    prices = []
    for promotion in promotions if isinstance(promotions, list) else []:
        if not isinstance(promotion, dict) or promotion.get("priceType") not in (COUPON_PRICE, MEMBER_PRICE):
            continue
        code = promotion.get("discountCouponCode") if promotion["priceType"] == COUPON_PRICE else None
        if promotion["priceType"] == COUPON_PRICE and not valid_discount_code(code):
            continue  # Without its code, the owner could not get this price.
        try:
            prices.append((shown_price(promotion.get("primaryPrice")), code))
        except ValueError:
            pass
    return min(prices, key=lambda item: (cents(item[0]), item[1] is not None), default=None)


def read_offer(payload, item_id):
    """Return the exact product at the lowest price an AlzaPlus+ member can get, its original price, photo and code."""
    product = payload["data"]
    if (type(product["id"]) is not int or str(product["id"]) != item_id
            or not isinstance(product["name"], str) or not product["name"].strip()):
        raise ValueError("alza_offer_identity")
    price, exact = shown_price(product["price"]), product["priceNoCurrency"]
    if type(exact) not in (int, float) or abs(cents(price) - exact * 100) >= 100:
        raise ValueError("alza_offer_price")
    original = None
    if product.get("cprice"):
        try:
            original = shown_price(product["cprice"])
        except ValueError:
            pass
    code = None
    if (promoted := promoted_price(product)) and cents(promoted[0]) < cents(price):
        price, code = promoted
    picture = product.get("img")
    return ({"name": " ".join(product["name"].split())[:200], "sku": item_id, "price": price, "currency": "CZK",
             "availability": visible_stock([product["avail"]]) if isinstance(product.get("avail"), str) else "unknown",
             "conditions_verification": "not_verified"},
            original if valid_original(original, price) else None,
            picture.partition("?")[0] if isinstance(picture, str) else None, code)


def read_days(payload, item_id, now):
    """Return the verified product name and its last known price for each day."""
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
    if not name:
        raise ValueError("alza_history_identity")
    return name, days


def window(days, today):
    return [[day.isoformat(), value] for day, value in days.items()
            if value is not None and day >= today - timedelta(days=WINDOW - 1)]


def read_series(payload, item_id, now):
    """Return today's offer from the daily series. An earlier price must not pass for a current one."""
    name, days = read_days(payload, item_id, now)
    current = days.get(now.date())
    if current is None:
        raise ValueError("alza_history_current")
    return ({"name": name, "sku": item_id, "price": current, "currency": "CZK", "availability": "unknown",
             "conditions_verification": "not_verified"}, window(days, now.date()))


def with_today(days, price, now):
    """Join earlier daily prices with the price just read from the shop."""
    today = now.date()
    return window({day: value for day, value in days.items() if day < today} | {today: price}, today)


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
