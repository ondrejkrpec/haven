"""Offline wishlist feasibility probe; never fetches URLs or executes page code."""

import argparse
from decimal import Decimal
from html import unescape
from html.parser import HTMLParser
import json
from pathlib import Path
import re
from urllib.parse import parse_qsl, urljoin, urlsplit

from scripts.wishlist_money import observed_price, valid_original
from scripts.wishlist_media import (
    DATART, DELONGHI, FLAMARO, HOMEWARE, MAGNUM, MAGNUM_IMAGE, MIRONET, POTTEN, image_url, may_be_shopify, product_image,
)

MAX_BYTES = 4 * 1024 * 1024
VOID = frozenset("area base br col embed hr img input link meta param source track wbr".split())
AVAILABILITY = {
    "InStock": "in_stock", "OutOfStock": "out_of_stock", "SoldOut": "out_of_stock",
    "PreOrder": "preorder", "BackOrder": "backorder", "LimitedAvailability": "limited",
    "Discontinued": "discontinued",
}
SHOPTET = frozenset({"www.momenti.cz", "www.ifantazie.cz", "www.kulina.cz"})
POTTEN_PRODUCT_PATH = re.compile(
    r"(?P<product>/p/[a-z0-9][a-z0-9-]*)(?:/(?P<variant>(?=[A-Z0-9-]{1,100}$)[A-Z0-9][A-Z0-9-]*-V[0-9]+))?"
)
SHOPIFY_PRODUCT_PATH = re.compile(r"(?:/collections/[a-z0-9][a-z0-9-]*)?(/products/[a-z0-9][a-z0-9-]*)")
HTML_PRODUCT_PATH = re.compile(r"/[a-z0-9][a-z0-9-]*\.html")
# The number in pid alone selects the De'Longhi variant. The shop rewrites the words before it.
DELONGHI_PATH = re.compile(r"/cs-cz/p/(?:[\w.%+-]+/)?[\w.%+-]+\.html", re.ASCII)
DELONGHI_PID = re.compile(r"[A-Z0-9]{6,20}")
DELONGHI_PRODUCT = "/cs-cz/p"
# Shops whose direct product link alone identifies the variant.
PRODUCT_PATHS = {
    POTTEN: POTTEN_PRODUCT_PATH, DATART: re.compile(r"/[a-z0-9][a-z0-9-]*(?:\.html)?"),
    FLAMARO: HTML_PRODUCT_PATH,
    MAGNUM: re.compile(r"/[a-z0-9][a-z0-9-]*"), MIRONET: re.compile(r"/[a-z0-9][a-z0-9-]*\+dp[0-9]{1,12}"),
    **dict.fromkeys(HOMEWARE, re.compile(r"/[a-z0-9][a-z0-9-]*/[a-z0-9][a-z0-9-]*")),
}
MAGNUM_STOCK_LABELS = {"skladem": "in_stock", "nedostupné": "out_of_stock"}
DATART_STOCK_LABELS = {"state-inStock": "in_stock", "state-atSupplier": "backorder", "state-onlyPickup": "limited"}
FLAMARO_STOCK_LABELS = {"skladem": "InStock", "na dotaz": "OutOfStock", "nedostupné": "OutOfStock",
                        "vyprodáno": "OutOfStock"}
GTIN_FIELDS = ("gtin", "gtin8", "gtin12", "gtin13", "gtin14")


class ExtractionError(ValueError):
    """Fixed diagnostics only; source content must not become an error message."""


def identity(url):
    if not isinstance(url, str) or len(url) > 4096 or any(ord(c) < 33 for c in url):
        raise ExtractionError("invalid_source_url")
    try:
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.port not in (None, 443)):
            raise ValueError
    except ValueError:
        raise ExtractionError("invalid_source_url") from None
    # Unknown query parameters are identity-bearing.
    query = tuple(sorted((k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True)
                         if not k.lower().startswith("utm_")
                         and not (parsed.hostname == POTTEN and k == "recommId")))
    host, path = parsed.hostname.lower(), parsed.path.rstrip("/") or "/"
    if may_be_shopify(host) and (product := SHOPIFY_PRODUCT_PATH.fullmatch(path)):
        path = product[1]
    if host == DELONGHI and DELONGHI_PATH.fullmatch(path):
        pids = [value for key, value in query if key == "pid"]
        if len(pids) == 1 and DELONGHI_PID.fullmatch(pids[0]):
            return host, DELONGHI_PRODUCT, (("pid", pids[0]),)
    return host, path, query


def type_name(value):
    return value.rsplit("/", 1)[-1].rsplit("#", 1)[-1] if isinstance(value, str) else ""


def types(record):
    value = record.get("@type", [])
    return {type_name(v) for v in (value if isinstance(value, list) else [value])}


class Node:
    def __init__(self, tag, attrs=()):
        self.tag, self.attrs, self.children = tag, dict(attrs), []

    def text(self):
        return "".join(child.text() if isinstance(child, Node) else child for child in self.children)


class Document(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node("document")
        self.stack = [self.root]
        self.nodes = []

    def handle_starttag(self, tag, attrs):
        if len(self.nodes) >= 50000 or len(self.stack) >= 128:
            raise ExtractionError("document_limit")
        node = Node(tag, attrs)
        self.stack[-1].children.append(node)
        self.nodes.append(node)
        if tag not in VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                break

    def handle_data(self, data):
        self.stack[-1].children.append(data)


def microdata(node):
    record = {"@type": node.attrs.get("itemtype", "")}
    pending = list(reversed(node.children))
    while pending:
        child = pending.pop()
        if not isinstance(child, Node):
            continue
        scoped = "itemscope" in child.attrs
        keys = child.attrs.get("itemprop", "").split()
        if keys:
            value = microdata(child) if scoped else next(
                (child.attrs[k] for k in ("content", "href", "src", "datetime") if k in child.attrs),
                child.text().strip(),
            )
            for key in keys:
                if key.startswith("@"):
                    raise ExtractionError("invalid_document")
                record.setdefault(key, []).append(value)
        if not scoped:
            pending.extend(reversed(child.children))
    return record


def ifantazie_availability(product):
    labels = []
    pending = [(product, False)]
    while pending:
        node, in_availability = pending.pop()
        classes = node.attrs.get("class", "").split()
        if "hidden" in node.attrs or "hidden" in classes or node.attrs.get("aria-hidden") == "true":
            continue
        in_availability |= "availability-value" in classes
        if (in_availability and "availability-label" in classes
                and node.attrs.get("data-testid") == "labelAvailability"):
            labels.append(" ".join(node.text().casefold().split()))
        pending.extend((child, in_availability) for child in node.children
                       if isinstance(child, Node) and "itemscope" not in child.attrs)
    if len(labels) != 1:
        return None
    label = labels[0]
    if label == "skladem":
        return "InStock"
    if re.fullmatch(r"k dodání do [1-9][0-9]? (?:pracovních )?(?:dnů|týdnů)", label):
        return "BackOrder"
    if label in {"dočasně nedostupné", "vyprodáno", "není skladem"}:
        return "OutOfStock"
    return None


def displayed_czk(text):
    match = re.fullmatch(r"([0-9]{1,9}|[0-9]{1,3}(?: [0-9]{3})+)(?:,([0-9]{1,2}))? Kč", " ".join(text.split()))
    if not match:
        raise ExtractionError("offer_unverified")
    whole, fraction = match.groups()
    return amount(whole.replace(" ", "") + "." + (fraction or "00"))


def kulina_public_price(product):
    prices = []
    pending = [(product, False)]
    while pending:
        node, in_price = pending.pop()
        classes = (node.attrs.get("class") or "").split()
        if ("hidden" in node.attrs or "hidden" in classes or node.attrs.get("aria-hidden") == "true"
                or node.tag in {"template", "script"}):
            continue
        in_price |= "p-final-price-wrapper" in classes
        if in_price and "price-final-holder" in classes:
            prices.append(node.text())
        pending.extend((child, in_price) for child in node.children
                       if isinstance(child, Node) and "itemscope" not in child.attrs)
    if len(prices) != 1:
        raise ExtractionError("offer_unverified")
    return displayed_czk(prices[0])


def json_products(value, depth=0):
    if depth > 64:
        raise ExtractionError("structured_data_limit")
    if isinstance(value, dict):
        if "Product" in types(value):
            yield value
        for child in value.values():
            yield from json_products(child, depth + 1)
    elif isinstance(value, list):
        for child in value:
            yield from json_products(child, depth + 1)


def values(record, key):
    value = record.get(key, [])
    return value if isinstance(value, list) else [value]


def one(record, key, *, required=True):
    candidates = values(record, key)
    if not candidates and not required:
        return None
    if not candidates or not all(isinstance(v, (str, int, Decimal)) and not isinstance(v, bool)
                                 for v in candidates):
        raise ExtractionError("missing_or_ambiguous_" + key)
    normalized = {str(v).strip() for v in candidates}
    if len(normalized) != 1 or not next(iter(normalized)):
        raise ExtractionError("missing_or_ambiguous_" + key)
    return next(iter(normalized))


def amount(value):
    try:
        return observed_price(value)
    except ValueError:
        raise ExtractionError("invalid_price") from None


def invalid_constant(value):
    raise ExtractionError("invalid_document")


def gtin_key(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:[0-9]{8}|[0-9]{12,14})", value) or not int(value):
        return None
    weighted = sum(int(digit) * (3 if index % 2 else 1) for index, digit in enumerate(reversed(value)))
    return value.zfill(14) if weighted % 10 == 0 else None


def exact_offer(products, requested, required_condition, *, identify=False, allow_unpriced=False):
    candidates, sources, images = {}, set(), set()
    barcodes = []
    for product, source in products:
        offers = values(product, "offers")
        for offer in offers:
            if not isinstance(offer, dict) or "Offer" not in types(offer):
                continue
            offer_url = one(offer, "url", required=False) or one(product, "url", required=False)
            if offer_url is None or identity(offer_url) != requested:
                continue
            if required_condition is not None and type_name(one(offer, "itemCondition", required=False)) != required_condition:
                raise ExtractionError("offer_condition_unverified")
            if (values(offer, "validForMemberTier") or values(offer, "eligibleQuantity")
                    or any(isinstance(p, dict) and (values(p, "validForMemberTier") or values(p, "eligibleQuantity"))
                           for p in values(offer, "priceSpecification"))):
                raise ExtractionError("conditional_offer")
            availability = AVAILABILITY.get(type_name(one(offer, "availability")))
            if availability is None:
                raise ExtractionError("unknown_availability")
            if (requested[0] == POTTEN or allow_unpriced) and availability == "out_of_stock":
                currency, price = None, None
            else:
                currency = one(offer, "priceCurrency")
                if not re.fullmatch(r"[A-Z]{3}", currency):
                    raise ExtractionError("invalid_currency")
                price = amount(one(offer, "price"))
            result = {
                "name": one(product, "name"), "sku": one(product, "sku", required=False),
                "price": price, "currency": currency,
                "availability": availability,
                "conditions_verification": "not_verified",
            }
            if len(offers) == 1 and result["sku"] and (image := product_image(product, offer_url)):
                images.add(image)
            if identify:
                # Product-level GTIN is only evidence when its offer is unambiguous.
                records = (offer, product) if len(offers) == 1 else (offer,)
                barcodes.extend(str(value).strip() for record in records for key in GTIN_FIELDS for value in values(record, key))
            signature = json.dumps(result, sort_keys=True)
            candidates[signature] = result
            sources.add(source)
    if len(candidates) > 1:
        raise ExtractionError("conflicting_offers")
    candidate = next(iter(candidates.values()), None)
    identities = {gtin_key(value) for value in barcodes}
    if candidate is not None and len(identities) == 1 and None not in identities:
        candidate["gtin"] = min(barcodes, key=len)
    return candidate, sorted(sources), next(iter(images)) if len(images) == 1 else None


def potten_product(products, document, requested, path, source_url):
    variant = path["variant"]
    product_identity = (POTTEN, path["product"], ())
    details = []
    for node in document.nodes:
        if node.tag != "script":
            continue
        match = re.match(r'\s*const productInfo = \{\s*skuId: [0-9]+,\s*variantSKUNumber: "([^"]*)",\s*detail: ',
                         node.text())
        if match:
            detail, _ = json.JSONDecoder(parse_constant=invalid_constant).raw_decode(node.text(), match.end())
            if (isinstance(detail, dict) and identity(detail.get("productUrl")) in (requested, product_identity)
                    and (variant is None or match[1] == variant == detail.get("skuNumber"))):
                details.append(detail)
    if len(details) != 1 or len(products) != 1 or products[0][1] != "jsonld":
        raise ExtractionError("potten_variant_unverified")
    detail = details[0]
    sku = detail.get("skuNumber")
    if not isinstance(sku, str) or not re.fullmatch(r"[A-Z0-9-]{1,100}", sku):
        raise ExtractionError("potten_variant_unverified")
    product, evidence = products[0]
    offers = values(product, "offers")
    if len(offers) != 1 or not isinstance(offers[0], dict) or identity(offers[0].get("url")) != requested:
        raise ExtractionError("potten_variant_unverified")
    if one(product, "name") != detail.get("name"):
        raise ExtractionError("potten_variant_unverified")
    image = None
    if variant:
        # Variant images can share the parent SKU's folder. Take the image from the selected variant row.
        selected = [row for row in values(detail, "variants") if isinstance(row, dict)
                    and row.get("variantSKUNumber") == sku]
        if len(selected) == 1 and selected[0].get("name") == detail["name"]:
            thumbnail = selected[0].get("mainImageThumbnail")
            thumbnail_query = "?f=WebP&w=48&q=85"
            if isinstance(thumbnail, str) and thumbnail.endswith(thumbnail_query):
                full_image = thumbnail.removesuffix(thumbnail_query) + "?f=WebP&w=1000&q=85"
                image = product_image({"sku": sku.rsplit("-V", 1)[0], "image": full_image}, source_url)
    return [({**product, "sku": sku, "gtin13": detail.get("ean")}, evidence)], image


def visible_nodes(root):
    pending = [root]
    while pending:
        node = pending.pop()
        if (node.tag in {"dialog", "noscript", "script", "template"} or "hidden" in node.attrs
                or node.attrs.get("aria-hidden") == "true"
                or "hidden" in (node.attrs.get("class") or "").split()):
            continue
        yield node
        pending.extend(child for child in reversed(node.children) if isinstance(child, Node))


def has_class(node, name):
    return name in (node.attrs.get("class") or "").split()


def crossed_out(nodes, current):
    """Read one crossed-out amount beside the verified price; an unclear claim never rejects the offer."""
    if current is None or len(nodes) != 1:
        return None
    text = "".join(child.text() if isinstance(child, Node) else child for child in nodes[0].children
                   if not isinstance(child, Node) or not has_class(child, "sr-only"))
    try:
        original = displayed_czk(spaced_thousands(text))
    except ExtractionError:
        return None
    return original if valid_original(original, current) else None


def spaced_thousands(text):
    # Some shops group thousands with a dot. Czech decimals use a comma, so three digits after a dot are a group.
    return re.sub(r"(?<=[0-9])\.(?=[0-9]{3}(?![0-9]))", " ", text)


def boxed_original(boxes, current_class, original_class, current):
    """Use a crossed-out price only from the one box that also displays the verified current price."""
    if len(boxes) != 1:
        return None
    box = list(visible_nodes(boxes[0]))
    try:
        if [displayed_czk(spaced_thousands(node.text())) for node in box if has_class(node, current_class)] != [current]:
            return None
    except ExtractionError:
        return None
    return crossed_out([node for node in box if has_class(node, original_class)], current)


def page_original(host, document, product, current):
    if host in SHOPTET and product is not None:
        boxes = [node for node in visible_nodes(product) if has_class(node, "p-final-price-wrapper")]
        return boxed_original(boxes, "price-final-holder", "price-standard", current)
    return None


def datart_offer(document, requested, *, identify):
    scripts = [node for node in document.nodes if node.tag == "script"
               and node.attrs.get("id") == "product-detail-micro-data"
               and node.attrs.get("type") == "application/ld+json"]
    details = [node for node in visible_nodes(document.root)
               if "product-detail-essential" in (node.attrs.get("class") or "").split()]
    if len(scripts) != 1 or len(details) != 1:
        raise ExtractionError("offer_unverified")
    product = json.loads(scripts[0].text(), parse_float=Decimal, parse_constant=invalid_constant)
    if (not isinstance(product, dict) or "Product" not in types(product)
            or any(identity(one(product, key)) != requested for key in ("@id", "mainEntityOfPage"))):
        raise ExtractionError("offer_unverified")
    offers = values(product, "offers")
    if len(offers) != 1 or not isinstance(offers[0], dict) or identity(one(offers[0], "url")) != requested:
        raise ExtractionError("offer_unverified")
    detail = list(visible_nodes(details[0]))
    headings = [node for node in detail if node.tag == "h1"
                and "product-detail-title" in (node.attrs.get("class") or "").split()]
    if len(headings) != 1 or headings[0].attrs.get("data-match") != one(product, "sku"):
        raise ExtractionError("offer_unverified")
    structured = offers[0]
    if type_name(one(structured, "availability")) == "InStoreOnly":
        structured = {**structured, "availability": "LimitedAvailability"}
    # During a sale the shop keeps the original amount in price. The displayed price below confirms the choice.
    if (sale := one(structured, "salePrice", required=False)) is not None:
        structured = {**structured, "price": sale}
    prices = [node.text().strip().removeprefix("Cena s DPH:") for node in detail
              if node.attrs.get("data-qa") == "actual-price"]
    if (type_name(one(structured, "availability")) == "OutOfStock" and one(structured, "price", required=False) == "0"
            and [" ".join(price.split()) for price in prices] == ["0 Kč"]):
        # A sold-out product can state zero instead of leaving the price out.
        structured, prices = {key: value for key, value in structured.items() if key != "price"}, []
    # The shop escapes the name for HTML inside its structured data.
    product = product | {"name": unescape(one(product, "name"))}
    offer, _, image = exact_offer([(product | {"offers": structured}, "jsonld")], requested, "NewCondition",
                                  allow_unpriced=not prices)
    if offer is None or (offer["price"] is not None and (
            offer["currency"] != "CZK" or len(prices) != 1
            or offer["price"] != displayed_czk(prices[0]))):
        raise ExtractionError("offer_unverified")
    for node in detail:
        classes = (node.attrs.get("class") or "").split()
        if "js-product-availability-state" in classes and any(
                DATART_STOCK_LABELS[label] != offer["availability"] for label in DATART_STOCK_LABELS.keys() & set(classes)):
            raise ExtractionError("offer_unverified")
    barcode = headings[0].attrs.get("data-ean")
    codes = {gtin_key(str(value)) for record in (product, structured)
             for key in GTIN_FIELDS for value in values(record, key)}
    if identify and gtin_key(barcode) and codes == {gtin_key(barcode)}:
        offer["gtin"] = barcode
    if original := crossed_out([node for node in detail
                                if "cut-price--strike" in (node.attrs.get("class") or "").split()], offer["price"]):
        offer["original_price"] = original
    images = [image_url(DATART, node.attrs.get("src")) for node in detail
              if node.tag == "img" and node.attrs.get("data-qa") == "product-gallery-main-image"]
    if image and len(images) == 1 and images[0]:
        if urlsplit(images[0]).path.split("/", 3)[-1] == urlsplit(image).path.split("/", 3)[-1]:
            return offer, images[0]
    return offer, None


def flamaro_image(document, detail, source_url, title):
    preview_images = {node.attrs.get("content") for node in document.nodes
                      if node.tag == "meta" and node.attrs.get("property") == "og:image"}
    images = []
    for node in detail:
        if (node.tag != "a" or node.attrs.get("data-fancybox") != "gallery[]"
                or node.attrs.get("data-caption") != title):
            continue
        for image in visible_nodes(node):
            if image.tag != "img":
                continue
            try:
                gallery_url = urljoin(source_url, node.attrs.get("href") or "")
                approved = image_url(FLAMARO, urljoin(source_url, image.attrs.get("src") or ""))
            except ValueError:
                continue
            if approved:
                # The primary gallery links to the larger copy of the exact image in Open Graph.
                full = approved.replace("/files/products_images/large/", "/files/products_images/xlarge/", 1)
                if full in preview_images and gallery_url == full:
                    images.append(approved)
    return images[0] if len(images) == 1 else None


def flamaro_offer(products, document, requested, source_url, required_condition, *, identify):
    records = [product for product, evidence in products if evidence == "jsonld"]
    details = [node for node in visible_nodes(document.root)
               if node.tag == "section" and "js-product-detail" in (node.attrs.get("class") or "").split()]
    page_urls = {identity(node.attrs.get("content")) for node in document.nodes
                 if node.tag == "meta" and node.attrs.get("property") == "og:url"}
    if len(records) != 1 or len(details) != 1 or page_urls != {requested}:
        raise ExtractionError("offer_unverified")
    product = records[0]
    detail = list(visible_nodes(details[0]))
    sku = one(product, "productID")
    title = one(product, "name")
    headings = [" ".join(node.text().split()) for node in detail if node.tag == "h1"]
    codes = [" ".join(node.text().split()) for node in detail if "code" in (node.attrs.get("class") or "").split()]
    orders = [node for node in detail if node.tag == "form" and "order" in (node.attrs.get("class") or "").split()]
    offers = values(product, "offers")
    if (headings != [" ".join(title.split())] or codes != ["Kód: " + sku] or len(orders) != 1
            or len(offers) != 1 or not isinstance(offers[0], dict) or "Offer" not in types(offers[0])):
        raise ExtractionError("offer_unverified")
    structured = offers[0]
    for record in (product, structured):
        stated_url = one(record, "url", required=False)
        if (stated_url is not None and identity(stated_url) != requested
                or one(record, "sku", required=False) not in (None, sku)):
            raise ExtractionError("offer_unverified")
    order = list(visible_nodes(orders[0]))
    labels = [" ".join(node.text().casefold().split()) for node in order
              if node.tag == "strong" and "availability" in (node.attrs.get("class") or "").split()]
    availability = FLAMARO_STOCK_LABELS.get(labels[0]) if len(labels) == 1 else None
    stated_stock = one(structured, "availability", required=False)
    if availability is None or (stated_stock is not None
                                and AVAILABILITY.get(type_name(stated_stock)) != AVAILABILITY[availability]):
        raise ExtractionError("offer_unverified")
    # This template omits Offer.url. The canonical and Open Graph URLs and visible SKU bind its single offer.
    scoped = {**product, "url": source_url, "sku": sku, "offers": {**structured, "availability": availability}}
    offer, _, _ = exact_offer([(scoped, "jsonld")], requested, required_condition,
                              identify=identify, allow_unpriced=availability == "OutOfStock")
    if availability != "OutOfStock":
        prices = [node.text() for box in order if "prices" in (box.attrs.get("class") or "").split()
                  for node in box.children if isinstance(node, Node) and node.tag == "strong"
                  and next(visible_nodes(node), None) is not None]
        if len(prices) != 1 or offer["currency"] != "CZK" or offer["price"] != displayed_czk(prices[0]):
            raise ExtractionError("offer_unverified")
        if original := crossed_out([node for box in order if "prices" in (box.attrs.get("class") or "").split()
                                    for node in box.children if isinstance(node, Node) and node.tag == "s"], offer["price"]):
            offer["original_price"] = original
    if (identify and "gtin" not in offer and not any(values(record, field) for record in (product, structured)
                                                     for field in GTIN_FIELDS)
            and product.get("brand") == product.get("manufacturer") == "Weber"
            and product.get("model") == sku and re.fullmatch(r"[1-9][0-9]{3,8}", sku)):
        offer["weber_article"] = sku
    return offer, flamaro_image(document, detail, source_url, title)


def magnum_offer(products, document, requested, *, identify):
    details = [node for node in visible_nodes(document.root) if has_class(node, "product-detail-content")]
    if len(details) != 1:
        raise ExtractionError("offer_unverified")
    detail = list(visible_nodes(details[0]))
    records = []
    for product, evidence in products:
        # The shop states four decimal places.
        offers = [{**offer, "price": re.sub(r"(\.[0-9]{2})0+$", r"\1", str(offer.get("price")))}
                  for offer in values(product, "offers") if isinstance(offer, dict)]
        records.append(({**product, "offers": offers}, evidence))
    offer, _, _ = exact_offer(records, requested, None)
    headings = [" ".join(node.text().split()) for node in detail if node.tag == "h1"]
    selected = [node.attrs.get("data-url") for node in detail if has_class(node, "product-variants-item")
                and (has_class(node, "active") or node.attrs.get("data-is-selected") == "True")]
    codes = {node.attrs.get("value") for node in detail if node.tag == "input" and node.attrs.get("name") == "skuId"}
    boxes = [node for node in detail if has_class(node, "product-detail-cart-prices")]
    if (offer is None or offer["currency"] != "CZK" or headings != [" ".join(offer["name"].split())]
            or any(url != requested[1] for url in selected) or codes - {offer["sku"]} or len(boxes) != 1):
        raise ExtractionError("offer_unverified")
    box = list(visible_nodes(boxes[0]))
    prices = [displayed_czk(node.text()) for node in box if has_class(node, "price-normal")]
    stock = {MAGNUM_STOCK_LABELS.get(" ".join(node.text().casefold().split()), offer["availability"])
             for node in box if has_class(node, "product-detail-stock-btn")}
    if prices != [offer["price"]] or stock - {offer["availability"]}:
        raise ExtractionError("offer_unverified")
    if original := crossed_out([node for old in box if has_class(old, "price-old")
                                for node in visible_nodes(old) if has_class(node, "line-through")], offer["price"]):
        offer["original_price"] = original
    # An outlet piece carries the barcode of the new product, so it must not match one.
    if identify and "outlet" not in (requested[1] + offer["name"]).casefold():
        rows = [[" ".join(cell.text().split()) for cell in node.children if isinstance(cell, Node)]
                for node in detail if has_class(node, "product-detail-info-top-item")]
        barcodes = [row[1] for row in rows if len(row) == 2 and row[0] == "EAN"]
        if len(barcodes) == 1 and gtin_key(barcodes[0]):
            offer["gtin"] = barcodes[0]
    photos = {re.sub(r".*/getmedia/([0-9a-f-]{36})/.*", r"\1", str(value))
              for product, _ in products for value in values(product, "image")}
    gallery = {node.attrs.get("data-img") for node in visible_nodes(document.root) if node.tag == "img"}
    images = [image for path in gallery if path and (image := image_url(MAGNUM, f"https://{MAGNUM}{path}"))
              and {MAGNUM_IMAGE.fullmatch(path)[1]} == photos]
    return offer, images[0] if len(images) == 1 else None


def mironet_offer(products, document, requested):
    nodes = list(visible_nodes(document.root))
    titles = [" ".join(node.text().split()) for box in nodes if has_class(box, "produkt_name")
              for node in visible_nodes(box) if node.tag == "h1"]
    codes = [node.text().strip() for node in nodes if node.attrs.get("id") == "copyTarget"]
    # The main box repeats its price in the bar that stays on screen.
    prices = {displayed_czk(node.text()) for box in nodes if has_class(box, "product_nakupni_udaje")
              for node in visible_nodes(box) if has_class(node, "product_dph")}
    offer, _, image = exact_offer(products, requested, None)
    # The structured name appends parameters to the displayed one.
    if (offer is None or len(products) != 1 or offer["currency"] != "CZK" or codes != [offer["sku"]]
            or prices != {offer["price"]} or len(titles) != 1 or not titles[0]
            or not " ".join(offer["name"].split()).startswith(titles[0])):
        raise ExtractionError("offer_unverified")
    offer["name"] = titles[0]
    return offer, image if image and image.rsplit("/", 1)[1].split(".")[0] == offer["sku"] else None


def extract(html, source_url, *, http_status=200, required_condition=None, identify=False):
    """Return a candidate; a shop can additionally require an explicit item condition."""
    output = {"schema_version": 1, "http_status": http_status, "model_calls": 0}
    if http_status in (401, 403, 429):
        return {**output, "status": "blocked", "reason": "source_http_" + str(http_status)}
    if http_status != 200:
        return {**output, "status": "unavailable", "reason": "source_http_error"}
    try:
        requested = identity(source_url)
        if len(html) > MAX_BYTES:
            raise ExtractionError("document_limit")
        text = html.decode("utf-8-sig", errors="strict") if isinstance(html, bytes) else html
        document = Document()
        document.feed(text)
        document.close()
        potten = requested[0] == POTTEN
        potten_path = POTTEN_PRODUCT_PATH.fullmatch(requested[1]) if potten else None
        kulina = requested[0] == "www.kulina.cz"
        flamaro = requested[0] == FLAMARO
        if potten and (not potten_path or requested[2]):
            raise ExtractionError("potten_variant_unverified")
        canonical = [identity(urljoin(source_url, n.attrs.get("href", "")) if potten else n.attrs.get("href"))
                     for n in document.nodes
                     if n.tag == "link" and n.attrs.get("rel") == "canonical"]
        if any(url[:2] != requested[:2] for url in canonical):
            raise ExtractionError("canonical_mismatch")
        if potten_path and potten_path["variant"] and set(canonical) != {requested}:
            raise ExtractionError("potten_variant_unverified")
        if requested[0] in (DATART, FLAMARO) and (
                not PRODUCT_PATHS[requested[0]].fullmatch(requested[1]) or requested[2] or set(canonical) != {requested}):
            raise ExtractionError("offer_unverified")
        if requested[0] == DATART:
            offer, image = datart_offer(document, requested, identify=identify)
            result = {**output, "status": "extracted", "reason": "structured_offer_candidate",
                      "evidence": ["jsonld"], "offer": offer}
            return result | {"image_url": image} if image else result
        if kulina and set(canonical) != {requested}:
            raise ExtractionError("canonical_mismatch")
        if requested[0] in (MAGNUM, MIRONET) and (
                not PRODUCT_PATHS[requested[0]].fullmatch(requested[1]) or requested[2]
                or (requested[0] == MIRONET and set(canonical) != {requested})):
            raise ExtractionError("offer_unverified")
        products = []
        kulina_detail = None
        shoptet_details = []
        for node in document.nodes:
            if "itemscope" in node.attrs and type_name(node.attrs.get("itemtype", "")) == "Product":
                if kulina:
                    if "p-detail" not in (node.attrs.get("class") or "").split():
                        continue
                    if kulina_detail is not None:
                        raise ExtractionError("offer_unverified")
                    kulina_detail = node
                shoptet_details.append(node)
                product = microdata(node)
                offers = values(product, "offers")
                if kulina and (identity(one(product, "url")) != requested or len(offers) != 1
                               or not isinstance(offers[0], dict) or identity(one(offers[0], "url")) != requested):
                    raise ExtractionError("offer_unverified")
                if (requested[0] == "www.ifantazie.cz" and len(offers) == 1 and isinstance(offers[0], dict)
                        and "availability" not in offers[0] and (stock := ifantazie_availability(node))):
                    offers[0]["availability"] = stock
                products.append((product, "microdata"))
            if not kulina and node.tag == "script" and node.attrs.get("type", "").lower() == "application/ld+json":
                # Flamaro can include raw newlines in user reviews within the Product record.
                value = json.loads(node.text(), parse_float=Decimal, parse_constant=invalid_constant, strict=not flamaro)
                products.extend((p, "jsonld") for p in json_products(value))
        if not products:
            raise ExtractionError("product_data_missing")
        potten_image = None
        if potten_path:
            products, potten_image = potten_product(products, document, requested, potten_path, source_url)
        if flamaro:
            offer, image = flamaro_offer(products, document, requested, source_url, required_condition, identify=identify)
            evidence = ["jsonld"]
        elif requested[0] == MAGNUM:
            offer, image = magnum_offer(products, document, requested, identify=identify)
            evidence = ["jsonld"]
        elif requested[0] == MIRONET:
            offer, image = mironet_offer(products, document, requested)
            evidence = ["jsonld"]
        else:
            offer, evidence, image = exact_offer(products, requested, required_condition, identify=identify)
        if offer is None:
            raise ExtractionError("exact_offer_missing")
        if kulina_detail is not None and (offer["currency"] != "CZK" or offer["price"] != kulina_public_price(kulina_detail)):
            raise ExtractionError("offer_unverified")
        result = {**output, "status": "extracted", "reason": "structured_offer_candidate",
                  "evidence": evidence, "offer": offer}
        shoptet_detail = shoptet_details[0] if len(shoptet_details) == 1 else None
        if original := page_original(requested[0], document, shoptet_detail, offer["price"]):
            offer["original_price"] = original
        if image := potten_image or image:
            result["image_url"] = image
        return result
    except (ExtractionError, UnicodeError, json.JSONDecodeError, RecursionError, ValueError) as error:
        reason = str(error) if isinstance(error, ExtractionError) else "invalid_document"
        return {**output, "status": "needs_review", "reason": reason}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--html", type=Path, required=True)
    parser.add_argument("--url", required=True)
    parser.add_argument("--http-status", type=int, default=200)
    args = parser.parse_args()
    try:
        with args.html.open("rb") as source:
            html = source.read(MAX_BYTES + 1)
        result = extract(html, args.url, http_status=args.http_status)
    except OSError:
        result = {"schema_version": 1, "status": "unavailable", "reason": "input_unavailable", "model_calls": 0}
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0 if result["status"] == "extracted" else 1


if __name__ == "__main__":
    raise SystemExit(main())
