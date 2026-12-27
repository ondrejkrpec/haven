"""Read an exact offer from the shared Homeware and eKitchenAid product page.

Neither shop publishes structured data, so the offer comes from the main product form.
"""

import re

from scripts.wishlist_extract import (
    AVAILABILITY, PRODUCT_PATHS, Document, ExtractionError, crossed_out, displayed_czk, has_class, identity, visible_nodes,
)
from scripts.wishlist_media import HOMEWARE, HOMEWARE_IMAGE, image_url

STOCK_LABELS = {"skladem": "InStock", "na objednávku": "BackOrder", "není skladem": "OutOfStock",
                "nedostupné": "OutOfStock", "vyprodáno": "OutOfStock"}


def only(nodes):
    nodes = list(nodes)
    if len(nodes) != 1:
        raise ExtractionError("offer_unverified")
    return nodes[0]


def text(node):
    return " ".join(node.text().split())


def gross(row):
    """The row states the price without VAT first. Only the labelled gross amount counts."""
    price = only(node for node in visible_nodes(row) if has_class(node, "price_with_vat"))
    if text(only(node for node in visible_nodes(price) if has_class(node, "vat"))) != "vč. DPH":
        raise ExtractionError("offer_unverified")
    return only(node for node in visible_nodes(price) if has_class(node, "cena"))


def public_offer(html, source_url):
    requested = identity(source_url)
    if requested[0] not in HOMEWARE or requested[2] or not PRODUCT_PATHS[requested[0]].fullmatch(requested[1]):
        raise ExtractionError("offer_unverified")
    document = Document()
    document.feed(html.decode("cp1250"))
    document.close()
    metadata = {}
    for node in document.nodes:
        if node.tag == "meta" and node.attrs.get("property") in ("og:url", "og:image"):
            metadata.setdefault(node.attrs["property"], []).append(node.attrs.get("content"))
    detail = list(visible_nodes(only(node for node in visible_nodes(document.root) if has_class(node, "podrob_polozka"))))
    form = list(visible_nodes(only(node for node in detail if node.attrs.get("id") == "pridej_polozku")))
    name = text(only(node for node in form if node.tag == "h1"))
    # A choice inside the form would leave the link without a single variant.
    if identity(only(metadata.get("og:url", []))) != requested or not name or any(node.tag == "select" for node in form):
        raise ExtractionError("offer_unverified")
    sku = only(node for node in form if node.tag == "input" and node.attrs.get("name") == "IDZ").attrs.get("value")
    if not sku or not re.fullmatch(r"[1-9][0-9]{0,11}", sku):
        raise ExtractionError("offer_unverified")
    rows = {}
    for node in form:
        cells = [child for child in visible_nodes(node) if child.tag == "td"] if node.tag == "tr" else []
        if len(cells) == 2:
            rows.setdefault(text(cells[0]), []).append(node)
    label = text(only(rows.get("Dostupnost:", []))).removeprefix("Dostupnost:").strip().casefold()
    if label not in STOCK_LABELS:
        raise ExtractionError("offer_unverified")
    availability = AVAILABILITY[STOCK_LABELS[label]]
    finals = [node for node in form if node.tag == "tr" and has_class(node, "final-price")]
    price = None if not finals and availability == "out_of_stock" else displayed_czk(text(gross(only(finals))))
    offer = {"name": name, "sku": sku, "price": price, "currency": "CZK" if price else None,
             "availability": availability, "conditions_verification": "not_verified"}
    if len(former := rows.get("Původní cena:", [])) == 1:
        try:
            amounts = [node for node in visible_nodes(gross(former[0])) if has_class(node, "cena")]
        except ExtractionError:
            amounts = []
        if original := crossed_out(amounts, price):
            offer["original_price"] = original
    photos = [node.attrs.get("src") for box in detail if box.attrs.get("id") == "lb_foto"
              for node in visible_nodes(box) if node.tag == "img"]
    shared = metadata.get("og:image", [])
    if len(photos) == len(shared) == 1 and photos[0] and (match := HOMEWARE_IMAGE.fullmatch(photos[0])):
        # Open Graph links the smaller copy of the same file.
        if shared[0] == f"https://{requested[0]}/images/sklady/1_{match[1]}":
            if picture := image_url(requested[0], f"https://{requested[0]}{photos[0]}"):
                offer["image_url"] = picture
    return offer
