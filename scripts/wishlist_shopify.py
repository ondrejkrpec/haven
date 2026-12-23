"""One reader for every Shopify shop, using its public Storefront API instead of the rendered page."""

import http.client
import json

from scripts.wishlist_collection import SHOPIFY_ADAPTER
from scripts.wishlist_discovery import CATALOG_QUERY, MAX_RESULTS, product_link
from scripts.wishlist_extract import gtin_key, identity
from scripts.wishlist_fetch import FetchError, connection, failure, offer_result, retry_delay
from scripts.wishlist_media import SHOPIFY, image_url, may_be_shopify
from scripts.wishlist_money import observed_price, valid_original
from scripts.wishlist_protocol import decode

# Shopify supports a version for a year and then answers with the oldest supported one. A test asks for the update in time.
API_VERSION = "2026-10"
MAX_BYTES = 256 * 1024
VARIANT_ID = "gid://shopify/ProductVariant/"
VARIANT = """id title sku barcode availableForSale currentlyNotInStock quantityRule { minimum }
  price { amount currencyCode } compareAtPrice { amount currencyCode }
  image { url(transform: {maxWidth: 800, maxHeight: 800}) }
  product { handle title requiresSellingPlan }"""
EXACT_VARIANT = "query($id: ID!) @inContext(country: CZ) { node(id: $id) { ... on ProductVariant { " + VARIANT + " } } }"
DEFAULT_VARIANT = ("query($handle: String!) @inContext(country: CZ) { product(handle: $handle) { "
                   "selectedOrFirstAvailableVariant { " + VARIANT + " } } }")
SEARCH = """query($query: String!, $first: Int!) @inContext(country: CZ) {
  search(query: $query, first: $first, types: PRODUCT) {
    nodes { ... on Product { handle variants(first: 50) { nodes { id barcode } } } } } }"""


def ask(shop, query, variables):
    """Return the API's data, or the failure that ends this read."""
    client = connection(shop, max_bytes=MAX_BYTES)
    try:
        client.request("POST", f"/api/{API_VERSION}/graphql.json", body=json.dumps({"query": query, "variables": variables}).encode(),
                       headers={"User-Agent": "HavenWishlistCollector/1.0", "Accept": "application/json",
                                "Content-Type": "application/json", "Accept-Encoding": "identity", "Connection": "close"})
        response = client.getresponse()
        status = response.status
        retry = retry_delay(response.getheader("Retry-After"))
        if status in (401, 403, 429):
            return None, failure("source_http_" + str(status), status="blocked", http_status=status, retry_after=retry)
        if 300 <= status < 400:
            return None, failure("redirect_denied", http_status=status)
        if status != 200 or retry:
            # Shopify reports a security rejection as 430.
            return None, failure("source_http_error", status="blocked" if status == 430 else "failed",
                                 http_status=status, retry_after=retry)
        if response.getheader("Content-Encoding", "identity").lower() != "identity":
            return None, failure("unsupported_encoding", http_status=status)
        if response.getheader("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
            return None, failure("unsupported_content_type", http_status=status)
        body = response.read(MAX_BYTES + 1)
        if len(body) > MAX_BYTES:
            return None, failure("document_limit", http_status=status)
        answer = decode(body, limit=MAX_BYTES)
    finally:
        client.close()
    if errors := answer.get("errors"):
        # The API reports its own rate limit inside a successful response.
        if any(error.get("extensions", {}).get("code") == "THROTTLED" for error in errors):
            return None, failure("source_http_429", status="blocked", http_status=429)
        return None, failure("offer_unverified", http_status=status)
    return answer["data"], None


def variant_number(variant):
    number = variant["id"].removeprefix(VARIANT_ID)
    if not number.isascii() or not number.isdecimal():
        raise ValueError("shopify_variant")
    return number


def variant_offer(shop, variant):
    """Read one variant's public price; a price with extra conditions is not an offer for one piece."""
    product, price = variant["product"], variant["price"]
    if product["requiresSellingPlan"] or variant["quantityRule"]["minimum"] != 1 or price["currencyCode"] != "CZK":
        raise ValueError("shopify_conditions")
    title = product["title"] + ("" if variant["title"] == "Default Title" else ", " + variant["title"])
    offer = {"name": " ".join(title.split())[:200].rstrip(),
             # Some shops leave the SKU empty. The variant number identifies the same choice.
             "sku": (variant["sku"] or "").strip() or "variant-" + variant_number(variant),
             "price": observed_price(price["amount"]), "currency": "CZK",
             "availability": "out_of_stock" if not variant["availableForSale"]
                             else "backorder" if variant["currentlyNotInStock"] else "in_stock",
             "conditions_verification": "not_verified"}
    if gtin_key(barcode := (variant["barcode"] or "").strip()):
        offer["gtin"] = barcode
    before = variant["compareAtPrice"]
    if before and before["currencyCode"] == "CZK" and float(before["amount"]) > 0:
        original = observed_price(before["amount"])
        if valid_original(original, offer["price"]):
            offer["original_price"] = original
    if picture := image_url(shop, (variant["image"] or {}).get("url")):
        offer["image_url"] = picture
    return offer


def fetch_offer(url, *, preview=False, identify=False):
    """Read the exact variant in the link. A bare product link means the variant the shop itself selects."""
    try:
        link = product_link(identity(url)[0], url)
        if link is None:
            return failure("destination_denied")
        shop, path, query = identity(link)
        if not may_be_shopify(shop):
            return failure("destination_denied")
        handle = path.removeprefix("/products/")
        if query:
            data, failed = ask(shop, EXACT_VARIANT, {"id": VARIANT_ID + query[0][1]})
            variant = data and data["node"]
        else:
            data, failed = ask(shop, DEFAULT_VARIANT, {"handle": handle})
            variant = data and data["product"] and data["product"]["selectedOrFirstAvailableVariant"]
        if failed:
            return failed
        if not variant or variant["product"]["handle"] != handle:
            return failure("offer_unverified", http_status=200)
        candidate = {"status": "extracted", "evidence": ["storefront_api"], "offer": variant_offer(shop, variant)}
        if not query:
            candidate["variant_url"] = f"{link}?variant={variant_number(variant)}"
        return offer_result(candidate, SHOPIFY_ADAPTER, shop, preview=preview, identify=identify)
    except FetchError as error:
        return failure(str(error))
    except (OSError, http.client.HTTPException):
        return failure("network_failed")
    except (AttributeError, KeyError, IndexError, ValueError, TypeError, OverflowError, RecursionError):
        return failure("offer_unverified", http_status=200)


def search(shop, query):
    """Suggest product links. A barcode search returns only variants that carry the same barcode."""
    result = {"http_status": None, "retry_after": 0, "urls": None}
    if shop not in SHOPIFY or not isinstance(query, str) or not CATALOG_QUERY.fullmatch(query):
        return result
    try:
        data, failed = ask(shop, SEARCH, {"query": query, "first": MAX_RESULTS})
        if failed:
            return result | {key: failed[key] for key in ("http_status", "retry_after")}
        result["http_status"] = 200
        barcode, found = gtin_key(query), []
        for product in data["search"]["nodes"]:
            link = f"https://{shop}/products/{product['handle']}"
            if barcode is None:
                found.append(link)
            else:
                found.extend(f"{link}?variant={variant_number(variant)}" for variant in product["variants"]["nodes"]
                             if gtin_key((variant["barcode"] or "").strip()) == barcode)
        result["urls"] = [link for value in found if (link := product_link(shop, value))][:MAX_RESULTS]
    except (AttributeError, KeyError, OSError, ValueError, TypeError, RecursionError, http.client.HTTPException):
        pass
    return result
