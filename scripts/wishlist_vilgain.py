"""Match a Vilgain Czech offer to its server-rendered variant picker."""

from decimal import Decimal
import json
import re
from urllib.parse import urljoin

from scripts.wishlist_extract import (
    Document, ExtractionError, Node, amount, exact_offer, identity, invalid_constant, json_products, one, types, values,
)
from scripts.wishlist_media import image_url

SHOP = "vilgain.cz"
PRODUCT_PATH = re.compile(
    r"(/[a-z0-9][a-z0-9-]*)(?:/(?:[a-z0-9][a-z0-9-]*-([1-9][0-9]*)|((?:[2-9]|[1-9][0-9]+)x[1-9][0-9]*)))?"
)


def require(condition):
    if not condition:
        raise ExtractionError("offer_unverified")


def product_path(url):
    host, path, query = identity(url)
    match = PRODUCT_PATH.fullmatch(path)
    require(host == SHOP and not query and match is not None)
    return match[1], match[2] or match[3]


def unique(items):
    require(len(items) == 1)
    return items[0]


def strict_object(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result)
        result[key] = value
    return result


def descendants(node):
    pending = [node]
    while pending:
        child = pending.pop()
        yield child
        pending.extend(item for item in reversed(child.children) if isinstance(item, Node))


def has_class(node, name):
    return name in (node.attrs.get("class") or "").split()


def visible_price(node):
    tips = [child for child in node.children
            if isinstance(child, Node) and child.tag in {"button", "span"} and has_class(child, "price-tip")
            and "data-price-tooltip" in child.attrs]
    if not tips:
        return node.text()
    tip = unique(tips)
    for child in node.children:
        if child is tip or (isinstance(child, Node) and child.tag == "span" and has_class(child, "sr-only")):
            continue
        require(not (child.text() if isinstance(child, Node) else child).strip())
    return tip.text()


def czk(text):
    price = re.fullmatch(r"([0-9]{1,9}|[0-9]{1,3}(?: [0-9]{3})+)(?:,([0-9]{1,2}))? Kč", " ".join(text.split()))
    require(price is not None)
    whole, fraction = price.groups()
    return amount(whole.replace(" ", "") + ("." + fraction if fraction else ""))


def display_prices(scope):
    return [czk(visible_price(node)) for node in descendants(scope)
            if has_class(node, "c-variant-picker-item__price--main")]


def stated_original(scope):
    """Read the crossed-out price of the selected variant without endangering its current price."""
    nodes = [node for node in descendants(scope) if has_class(node, "c-variant-picker-item__price--base")]
    try:
        return czk(unique(nodes).text())
    except ExtractionError:
        return None


def picker_selection(picker):
    selected = []
    for node in descendants(picker):
        for child in node.children:
            if not isinstance(child, Node):
                continue
            attrs = child.attrs
            radio = (node.tag == "label" and child.tag == "input" and attrs.get("type") == "radio"
                     and "checked" in attrs and "data-input-sync-init" in attrs)
            option = (node.tag == "select" and child.tag == "option" and "selected" in attrs
                      and "data-input-sync-init" in node.attrs)
            if (radio or option) and "data-variant-select-parent" in (node.attrs if option else attrs):
                selected.append((node, child))
    return unique(selected)


def variant_image(document, name):
    def metadata(field):
        return [node.attrs.get("content") or "" for node in document.nodes
                if node.tag == "meta" and node.attrs.get("property") == field]

    titles = [" ".join(title.split()) for title in metadata("og:title")]
    images = metadata("og:image")
    if titles == [name] and len(images) == 1:
        return image_url(SHOP, images[0])
    return None


def public_offer(html, url):
    base, requested_sku = product_path(url)
    document = Document()
    document.feed(html.decode("utf-8-sig"))
    document.close()
    picker = unique([node for node in document.nodes if node.attrs.get("id") == "snippet--chooseVariant"])
    scope, selected = picker_selection(picker)
    data = json.loads(selected.attrs.get("data-custom-properties") or "null", object_pairs_hook=strict_object)
    history = data.get("history") if isinstance(data, dict) else None
    require(isinstance(history, dict) and history.get("redirect") is None)
    path = history.get("url")
    require(isinstance(path, str) and path.startswith("/") and not path.startswith("//"))
    variant_url = urljoin(f"https://{SHOP}", path)
    variant_base, sku = product_path(variant_url)
    require(variant_base == base and sku is not None and sku == selected.attrs.get("value"))
    require(requested_sku in (None, sku) and (requested_sku is None or identity(url) == identity(variant_url)))
    canonical = unique([node for node in document.nodes if node.tag == "link" and node.attrs.get("rel") == "canonical"])
    require(identity(canonical.attrs.get("href")) in ((SHOP, base, ()), identity(variant_url)))

    if selected.tag == "option":
        scope = unique([node for node in descendants(picker)
                        if node.attrs.get("id") == f"chooseVariant-variant-template-{sku}"])
    prices = display_prices(scope)
    controls = unique([node for node in document.nodes
                       if node.attrs.get("id") == f"snippet-chooseVariant-buyVariant-{sku}"])
    cart = [node for node in descendants(controls) if node.tag == "button" and has_class(node, "buycontrol-cart")]
    watch = [node for node in descendants(controls) if node.tag == "button" and has_class(node, "watchdog__button")]
    require(len(cart) + len(watch) == 1)
    name = " ".join(unique(cart or watch).text().partition(":")[2].split())
    require(bool(name))
    if "x" in sku:
        name = f"{name} – balení {sku.partition('x')[0]} ks"

    products = []
    for node in document.nodes:
        if node.tag == "script" and (node.attrs.get("type") or "").lower() == "application/ld+json":
            record = json.loads(node.text(), parse_float=Decimal, parse_constant=invalid_constant,
                                object_pairs_hook=strict_object)
            products.extend(product for product in json_products(record)
                            if one(product, "url", required=False) == f"https://{SHOP}{base}")
    product = unique(products)
    offers = []
    for group in values(product, "offers"):
        require(isinstance(group, dict))
        offers.extend(values(group, "offers") if "AggregateOffer" in types(group) else [group])
    matching = [offer for offer in offers if isinstance(offer, dict)
                and one(offer, "url", required=False) == variant_url]
    if watch and not matching and not prices:
        offer = {"name": name, "sku": sku, "price": None, "currency": None, "availability": "out_of_stock",
                 "conditions_verification": "not_verified"}
    else:
        source = {"name": name, "sku": sku, "offers": [unique(matching)]}
        offer, _, _ = exact_offer([(source, "jsonld")], identity(variant_url), "NewCondition")
        require(offer is not None and offer["currency"] == "CZK" and prices == [offer["price"]])
        require(bool(watch) == (offer["availability"] == "out_of_stock"))
        require(bool(watch) or offer["availability"] in {"in_stock", "limited", "preorder", "backorder"})

    result = {"status": "extracted", "evidence": ["jsonld"], "offer": offer, "original_price": stated_original(scope)}
    if requested_sku is None:
        result["variant_url"] = variant_url
    elif "x" not in sku and (picture := variant_image(document, name)):
        result["image_url"] = picture
    return result
