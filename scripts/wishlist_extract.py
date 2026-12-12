"""Offline wishlist feasibility probe; never fetches URLs or executes page code."""

import argparse
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
import json
from pathlib import Path
import re
from urllib.parse import parse_qsl, urljoin, urlsplit

from scripts.wishlist_media import DATART, POTTEN, image_url, product_image

MAX_BYTES = 4 * 1024 * 1024
VOID = frozenset("area base br col embed hr img input link meta param source track wbr".split())
AVAILABILITY = {
    "InStock": "in_stock", "OutOfStock": "out_of_stock", "SoldOut": "out_of_stock",
    "PreOrder": "preorder", "BackOrder": "backorder", "LimitedAvailability": "limited",
    "Discontinued": "discontinued",
}
POTTEN_PRODUCT_PATH = re.compile(r"/p/[a-z0-9][a-z0-9-]*")
DATART_PRODUCT_PATH = re.compile(r"/[a-z0-9][a-z0-9-]*\.html")
DATART_STOCK_LABELS = {"state-inStock": "in_stock", "state-atSupplier": "backorder", "state-onlyPickup": "limited"}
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
    return parsed.hostname.lower(), parsed.path.rstrip("/") or "/", query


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
    # Schema prices use decimal points, without display formatting or separators.
    if not re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,2})?", value):
        raise ExtractionError("invalid_price")
    try:
        result = Decimal(value)
    except InvalidOperation:
        raise ExtractionError("invalid_price") from None
    if result <= 0:
        raise ExtractionError("invalid_price")
    return format(result.quantize(Decimal("0.01")), "f")


def invalid_constant(value):
    raise ExtractionError("invalid_document")


def single_fabini_variant(products, requested):
    host, path, query = requested
    if host != "www.fabini.cz" or not path.startswith("/products/") or query:
        return None
    variants, linked = set(), False
    for product, source in products:
        if source != "jsonld":
            continue
        product_url = one(product, "url", required=False)
        main_product = product_url is not None and identity(product_url) == requested
        for offer in values(product, "offers"):
            if not isinstance(offer, dict) or "Offer" not in types(offer):
                if main_product:
                    return None
                continue
            offer_url = one(offer, "url", required=False)
            offer_identity = identity(offer_url) if offer_url is not None else None
            if offer_identity is None or offer_identity[:2] != (host, path):
                if main_product:
                    return None
                continue
            offer_query = offer_identity[2]
            if (len(offer_query) != 1 or offer_query[0][0] != "variant"
                    or not re.fullmatch(r"[1-9][0-9]{0,19}", offer_query[0][1])):
                return None
            variants.add(offer_query[0][1])
            linked |= main_product
    if linked and len(variants) == 1:
        return f"https://{host}{path}?variant={variants.pop()}"
    return None


def roborock_variants(products, requested):
    host, path, query = requested
    if not re.fullmatch(r"/products/[a-z0-9][a-z0-9-]*", path):
        return [], None
    variants, defaults = [], set()
    for product, source in products:
        if source != "jsonld":
            continue
        product_url = one(product, "url", required=False)
        if product_url is None or identity(product_url) != (host, path, ()):
            continue
        selected_sku = one(product, "sku", required=False)
        offers = [(offer, one(offer, "sku", required=False)) for offer in values(product, "offers")
                  if isinstance(offer, dict) and "Offer" in types(offer)]
        selected_is_unique = selected_sku is not None and sum(sku == selected_sku for _, sku in offers) == 1
        for offer, sku in offers:
            url = one(offer, "url", required=False)
            if url is None or sku is None:
                continue
            offer_host, offer_path, offer_query = identity(url)
            if ((offer_host, offer_path) != (host, path) or len(offer_query) != 1
                    or offer_query[0][0] != "variant" or not re.fullmatch(r"[1-9][0-9]{0,19}", offer_query[0][1])):
                continue
            image = values(offer, "image") or (values(product, "image") if selected_sku == sku else [])
            scoped = {key: value for key, value in product.items()
                      if key not in GTIN_FIELDS or (selected_is_unique and selected_sku == sku)}
            variants.append(({**scoped, "sku": sku, "offers": [offer], "image": image}, source))
            if selected_sku == sku:
                defaults.add(f"https://{host}{path}?variant={offer_query[0][1]}")
    default = defaults.pop() if not query and len(defaults) == 1 else None
    return variants, default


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


def potten_product(products, document, requested):
    details = []
    for node in document.nodes:
        if node.tag != "script":
            continue
        match = re.match(r"\s*const productInfo = \{\s*skuId: [0-9]+,\s*variantSKUNumber: \"[^\"]*\",\s*detail: ",
                         node.text())
        if match:
            detail, _ = json.JSONDecoder(parse_constant=invalid_constant).raw_decode(node.text(), match.end())
            if isinstance(detail, dict) and identity(detail.get("productUrl")) == requested:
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
    return [({**product, "sku": sku, "gtin13": detail.get("ean")}, evidence)]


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
    prices = [node.text() for node in detail if node.attrs.get("data-qa") == "actual-price"]
    offer, _, image = exact_offer([(product | {"offers": structured}, "jsonld")], requested, "NewCondition",
                                  allow_unpriced=not prices)
    if offer is None or (offer["price"] is not None and (
            offer["currency"] != "CZK" or len(prices) != 1
            or offer["price"] != displayed_czk(prices[0].strip().removeprefix("Cena s DPH:")))):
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
    images = [image_url(DATART, node.attrs.get("src")) for node in detail
              if node.tag == "img" and node.attrs.get("data-qa") == "product-gallery-main-image"]
    if image and len(images) == 1 and images[0]:
        if urlsplit(images[0]).path.split("/", 3)[-1] == urlsplit(image).path.split("/", 3)[-1]:
            return offer, images[0]
    return offer, None


def extract(html, source_url, *, http_status=200, required_condition=None, resolve_fabini_variant=False, identify=False):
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
        kulina = requested[0] == "www.kulina.cz"
        if potten and (not POTTEN_PRODUCT_PATH.fullmatch(requested[1]) or requested[2]):
            raise ExtractionError("potten_variant_unverified")
        canonical = [identity(urljoin(source_url, n.attrs.get("href", "")) if potten else n.attrs.get("href"))
                     for n in document.nodes
                     if n.tag == "link" and n.attrs.get("rel") == "canonical"]
        if any(url[:2] != requested[:2] for url in canonical):
            raise ExtractionError("canonical_mismatch")
        if requested[0] == DATART:
            if not DATART_PRODUCT_PATH.fullmatch(requested[1]) or requested[2] or set(canonical) != {requested}:
                raise ExtractionError("offer_unverified")
            offer, image = datart_offer(document, requested, identify=identify)
            result = {**output, "status": "extracted", "reason": "structured_offer_candidate",
                      "evidence": ["jsonld"], "offer": offer}
            return result | {"image_url": image} if image else result
        if kulina and set(canonical) != {requested}:
            raise ExtractionError("canonical_mismatch")
        products = []
        kulina_detail = None
        for node in document.nodes:
            if "itemscope" in node.attrs and type_name(node.attrs.get("itemtype", "")) == "Product":
                if kulina:
                    if "p-detail" not in (node.attrs.get("class") or "").split():
                        continue
                    if kulina_detail is not None:
                        raise ExtractionError("offer_unverified")
                    kulina_detail = node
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
                value = json.loads(node.text(), parse_float=Decimal, parse_constant=invalid_constant)
                products.extend((p, "jsonld") for p in json_products(value))
        if not products:
            raise ExtractionError("product_data_missing")
        variant_url = None
        if potten:
            products = potten_product(products, document, requested)
        if requested[0] == "cz.roborock.com":
            products, variant_url = roborock_variants(products, requested)
        offer, evidence, image = exact_offer(products, identity(variant_url) if variant_url else requested,
                                             required_condition, identify=identify)
        if offer is None and resolve_fabini_variant and requested in canonical:
            variant_url = single_fabini_variant(products, requested)
            if variant_url:
                offer, evidence, image = exact_offer(
                    [(product, source) for product, source in products if source == "jsonld"],
                    identity(variant_url), required_condition, identify=identify)
        if offer is None:
            raise ExtractionError("exact_offer_missing")
        if kulina_detail is not None and (offer["currency"] != "CZK" or offer["price"] != kulina_public_price(kulina_detail)):
            raise ExtractionError("offer_unverified")
        result = {**output, "status": "extracted", "reason": "structured_offer_candidate",
                  "evidence": evidence, "offer": offer}
        if variant_url:
            result["variant_url"] = variant_url
        if image:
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
