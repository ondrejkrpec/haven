"""Read an exact offer from the Czech De'Longhi store page.

The structured offer states no SKU. The page's embedded product record carries it together with the stock and barcode.
"""

from decimal import Decimal
import json
import re

from scripts.wishlist_extract import (
    DELONGHI_PRODUCT, AVAILABILITY, Document, ExtractionError, amount, displayed_czk, gtin_key, identity, invalid_constant,
    json_products, one, type_name, values, visible_nodes,
)
from scripts.wishlist_media import DELONGHI, product_image
from scripts.wishlist_money import valid_original

CURRENT = "aktuální cena "
FORMER = "původní cena "
# The merchant appends its regional article revision to the displayed model.
REVISION = re.compile(r"(?: EX:[0-9]+)+\Z")


def only(items):
    items = list(items)
    if len(items) != 1:
        raise ExtractionError("offer_unverified")
    return items[0]


def parsed(node):
    return json.loads(node.text(), parse_float=Decimal, parse_constant=invalid_constant)


def product_record(document, pid):
    state = parsed(only(node for node in document.nodes if node.tag == "script" and node.attrs.get("id") == "mobify-data"))
    for key in ("__PRELOADED_STATE__", "__reactQuery", "queries"):
        state = state.get(key) if isinstance(state, dict) else None
    records = [query["state"].get("data") for query in state or []
               if isinstance(query, dict) and isinstance(query.get("state"), dict)]
    return only(record for record in records
                if isinstance(record, dict) and record.get("id") == pid and isinstance(record.get("inventory"), dict))


def stock(inventory):
    if inventory.get("orderable") is False:
        return "out_of_stock"
    if inventory.get("orderable") is not True:
        raise ExtractionError("offer_unverified")
    level = inventory.get("stockLevel")
    if isinstance(level, (int, Decimal)) and level > 0:
        return "in_stock"
    # The shop offers a product awaiting delivery as "Předobjednat nyní" in both cases.
    if inventory.get("backorderable") is True or inventory.get("preorderable") is True:
        return "preorder"
    raise ExtractionError("offer_unverified")


def labelled(nodes, label):
    return {displayed_czk(value.removeprefix(label)) for node in nodes
            if (value := " ".join((node.attrs.get("aria-label") or "").split())).startswith(label)}


def public_offer(html, source_url):
    requested = identity(source_url)
    if requested[:2] != (DELONGHI, DELONGHI_PRODUCT):
        raise ExtractionError("offer_unverified")
    pid = requested[2][0][1]
    document = Document()
    document.feed(html.decode("utf-8-sig"))
    document.close()
    canonical = only(node for node in document.nodes if node.tag == "link" and node.attrs.get("rel") == "canonical")
    product = only(found for node in document.nodes
                   if node.tag == "script" and node.attrs.get("type") == "application/ld+json"
                   for found in json_products(parsed(node)))
    structured = only(values(product, "offers"))
    if (not isinstance(structured, dict) or identity(canonical.attrs.get("href")) != requested
            or identity(one(structured, "url")) != requested):
        raise ExtractionError("offer_unverified")
    record = product_record(document, pid)
    price = amount(one(structured, "price"))
    nodes = list(visible_nodes(document.root))
    if (one(structured, "priceCurrency") != "CZK" or record.get("currency") != "CZK"
            or amount(one(record, "price")) != price or price not in labelled(nodes, CURRENT)
            or record.get("minOrderQuantity", 1) != 1 or record.get("c_isSubscription") in (True, "true")):
        raise ExtractionError("offer_unverified")
    availability = stock(record["inventory"])
    stated = AVAILABILITY.get(type_name(one(structured, "availability")))
    if stated is None or (stated == "out_of_stock") != (availability == "out_of_stock"):
        raise ExtractionError("offer_unverified")
    # Some new products have no structured name yet, only the displayed title.
    name = product.get("name") or only(node for node in nodes if node.tag == "h1").text()
    name = REVISION.sub("", " ".join(name.split())) if isinstance(name, str) else ""
    if not name:
        raise ExtractionError("offer_unverified")
    refurbished = record.get("c_isSecondChoice") is True
    offer = {"name": name + " (repasované)" * refurbished, "sku": pid, "price": price, "currency": "CZK",
             "availability": availability, "conditions_verification": "not_verified"}
    barcode = record.get("ean")
    if not refurbished and gtin_key(barcode):
        offer["gtin"] = barcode
    try:
        # The page can also cross out the total of a bundle, which no price of this product matches.
        former = labelled(nodes, FORMER) & {
            amount(one(tier, "price")) for tier in values(record, "tieredPrices") if isinstance(tier, dict)}
    except ExtractionError:
        former = set()
    if len(former) == 1 and valid_original(original := next(iter(former)), price):
        offer["original_price"] = original
    if picture := product_image(product, source_url):
        offer["image_url"] = picture
    return offer
