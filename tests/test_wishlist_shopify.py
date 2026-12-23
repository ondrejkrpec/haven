"""One Storefront API reader serves every supported Shopify shop; all answers here are synthetic."""

from contextlib import contextmanager
from datetime import date
import json
import unittest
from unittest.mock import Mock, patch

from scripts import wishlist_fetch, wishlist_shopify as shopify
from scripts.wishlist_collection import ADAPTERS, SHOPIFY_ADAPTER, validate_result
from scripts.wishlist_discovery import catalog, product_link
from scripts.wishlist_fetch import FetchError, fetch
from scripts.wishlist_media import IMAGE_HOSTS, SHOPIFY, image_url

BARCODE = "1234567890128"
PICTURE = "https://cdn.shopify.com/s/files/1/0000/0000/0001/files/Synthetic-pan_01_800x800.webp?v=100"


def variant(number="1001", **fields):
    return {"id": shopify.VARIANT_ID + number, "title": "Default Title", "sku": "SYNTHETIC-1", "barcode": BARCODE,
            "availableForSale": True, "currentlyNotInStock": False, "quantityRule": {"minimum": 1},
            "price": {"amount": "249.9", "currencyCode": "CZK"}, "compareAtPrice": None, "image": {"url": PICTURE},
            "product": {"handle": "synthetic", "title": "Synthetic pan", "requiresSellingPlan": False}} | fields


def money(amount, currency="CZK"):
    return {"amount": amount, "currencyCode": currency}


class ShopifyTests(unittest.TestCase):
    @contextmanager
    def answers(self, *rows):
        clients = []
        for status, headers, body in rows:
            headers = {"Content-Type": "application/json; charset=utf-8"} | headers
            response = Mock(status=status)
            response.getheader.side_effect = lambda key, default=None, headers=headers: headers.get(key, default)
            raw = body if isinstance(body, bytes) else json.dumps(body).encode()
            response.read.side_effect = lambda size, raw=raw: raw[:size]
            clients.append(Mock(getresponse=Mock(return_value=response)))
        with patch.object(shopify, "connection", side_effect=clients) as connect:
            yield clients, connect

    def exact(self, node, url="https://roborock.cz/products/synthetic?variant=1001", **options):
        with self.answers((200, {}, {"data": {"node": node}})):
            return fetch(url, SHOPIFY_ADAPTER, **options)

    def test_every_shop_uses_the_same_reader_for_the_exact_variant(self):
        for shop in SHOPIFY:
            url = f"https://{shop}/products/synthetic?variant=1001"
            node = variant(compareAtPrice=money("399.0"))
            with self.subTest(shop=shop), self.answers((200, {}, {"data": {"node": node}})) as (clients, connect):
                result = fetch(url + "&utm_source=synthetic", SHOPIFY_ADAPTER, preview=True, identify=True)
                self.assertEqual(ADAPTERS[shop], SHOPIFY_ADAPTER)
                self.assertEqual(result, {
                    "status": "ok", "reason": "structured_offer_candidate", "http_status": 200, "retry_after": 0,
                    "offer": {"name": "Synthetic pan", "sku": "SYNTHETIC-1", "price": "249.90", "currency": "CZK",
                              "availability": "in_stock", "conditions_verification": "not_verified"},
                    "original_price": "399.00", "image_url": PICTURE, "gtin": BARCODE})
                connect.assert_called_once_with(shop, max_bytes=shopify.MAX_BYTES)
                call = clients[0].request.call_args
                self.assertEqual(call.args, ("POST", f"/api/{shopify.API_VERSION}/graphql.json"))
                self.assertEqual(call.kwargs["headers"]["User-Agent"], "HavenWishlistCollector/1.0")
                self.assertFalse({"Cookie", "Authorization"} & call.kwargs["headers"].keys())
                sent = json.loads(call.kwargs["body"])
                self.assertEqual(sent["variables"], {"id": shopify.VARIANT_ID + "1001"})
                self.assertIn("@inContext(country: CZ)", sent["query"])
                clients[0].close.assert_called_once()
                validate_result(result, shop=shop)

    def test_bare_and_collection_links_use_and_pin_the_variant_selected_by_the_shop(self):
        node = variant("1002", title="28 cm")
        reply = (200, {}, {"data": {"product": {"selectedOrFirstAvailableVariant": node}}})
        for path in ("/products/synthetic", "/collections/synthetic-pans/products/synthetic"):
            with self.subTest(path=path), self.answers(reply, reply) as (clients, _):
                result = fetch("https://www.fabini.cz" + path, SHOPIFY_ADAPTER, preview=True)
                self.assertEqual(result["variant_url"], "https://www.fabini.cz/products/synthetic?variant=1002")
                self.assertEqual(result["offer"]["name"], "Synthetic pan, 28 cm")
                self.assertEqual(json.loads(clients[0].request.call_args.kwargs["body"])["variables"], {"handle": "synthetic"})
                collected = fetch("https://www.fabini.cz" + path, SHOPIFY_ADAPTER)
                self.assertEqual(collected["offer"], result["offer"])
                self.assertNotIn("variant_url", collected)

    def test_stock_missing_sku_and_weak_metadata_keep_the_verified_price(self):
        for fields, expected in (({"availableForSale": False}, "out_of_stock"),
                                 ({"availableForSale": False, "currentlyNotInStock": True}, "out_of_stock"),
                                 ({"currentlyNotInStock": True}, "backorder")):
            result = self.exact(variant(**fields))
            self.assertEqual((result["offer"]["availability"], result["offer"]["price"]), (expected, "249.90"))
        for empty in (None, "", "  "):
            self.assertEqual(self.exact(variant(sku=empty))["offer"]["sku"], "variant-1001")
        for before in (money("249.9"), money("199.0"), money("0.0"), money("399.0", "EUR")):
            self.assertNotIn("original_price", self.exact(variant(compareAtPrice=before)))
        result = self.exact(variant(barcode="FG004914", image={"url": "https://other.example/synthetic.png"}), identify=True)
        self.assertEqual(result["status"], "ok")
        self.assertFalse({"gtin", "image_url"} & result.keys())
        self.assertEqual(self.exact(variant(image=None, barcode=None), identify=True)["status"], "ok")
        self.assertEqual(len(self.exact(variant(product=variant()["product"] | {"title": "x" * 255}))["offer"]["name"]), 200)

    def test_missing_foreign_conditional_or_malformed_offers_stay_unverified(self):
        product = variant()["product"]
        for node in (None, {}, variant(price=money("9.9", "EUR")), variant(price=money("0.0")), variant(price=None),
                     variant(quantityRule={"minimum": 6}), variant(product=product | {"requiresSellingPlan": True}),
                     variant(product=product | {"handle": "different"}), variant(id="gid://shopify/Product/1001", sku="")):
            with self.subTest(node=node):
                self.assertEqual(self.exact(node)["reason"], "offer_unverified")
        for product in (None, {"selectedOrFirstAvailableVariant": None}):
            with self.answers((200, {}, {"data": {"product": product}})):
                self.assertEqual(fetch("https://roborock.cz/products/synthetic", SHOPIFY_ADAPTER)["reason"], "offer_unverified")

    def test_refusals_and_limits_are_reported_without_a_second_request(self):
        throttled = {"errors": [{"message": "Throttled", "extensions": {"code": "THROTTLED"}}]}
        for row, expected in (
                ((429, {"Retry-After": "60"}, b""), ("blocked", "source_http_429", 429, 60)),
                ((403, {}, b""), ("blocked", "source_http_403", 403, 0)),
                ((430, {}, b""), ("blocked", "source_http_error", 430, 0)),
                ((200, {}, throttled), ("blocked", "source_http_429", 429, 0)),
                ((200, {"Retry-After": "30"}, {}), ("failed", "source_http_error", 200, 30)),
                ((200, {}, {"errors": [{"message": "Synthetic"}]}), ("failed", "offer_unverified", 200, 0)),
                ((404, {}, b""), ("failed", "source_http_error", 404, 0)),
                ((302, {"Location": "https://other.example/"}, b""), ("failed", "redirect_denied", 302, 0)),
                ((200, {"Content-Type": "text/html"}, b"<html>"), ("failed", "unsupported_content_type", 200, 0)),
                ((200, {"Content-Encoding": "gzip"}, b"{}"), ("failed", "unsupported_encoding", 200, 0)),
                ((200, {}, b"x" * (shopify.MAX_BYTES + 1)), ("failed", "document_limit", 200, 0)),
                ((200, {}, b"not json"), ("failed", "offer_unverified", 200, 0))):
            with self.subTest(expected=expected), self.answers(row) as (_, connect):
                result = fetch("https://roborock.cz/products/synthetic?variant=1001", SHOPIFY_ADAPTER)
                self.assertEqual(tuple(result[key] for key in ("status", "reason", "http_status", "retry_after")), expected)
                validate_result(result)
                connect.assert_called_once()
        for error, reason in ((FetchError("destination_denied"), "destination_denied"), (OSError(), "network_failed")):
            with patch.object(shopify, "connection", side_effect=error):
                self.assertEqual(fetch("https://roborock.cz/products/synthetic", SHOPIFY_ADAPTER)["reason"], reason)

    def test_other_hosts_and_pages_never_receive_a_request(self):
        with self.answers() as (_, connect):
            for url in ("https://www.momenti.cz/products/synthetic", "https://www.alza.cz/products/synthetic",
                        "https://shop.example.com/synthetic", "https://shop.example.com/products/synthetic?currency=EUR",
                        "https://roborock.cz/cart", "https://roborock.cz/products/synthetic?checkout=true",
                        "https://roborock.cz/products/synthetic?variant=1&variant=2",
                        "https://roborock.cz/products/synthetic?variant=invalid"):
                with self.subTest(url=url):
                    self.assertEqual(fetch(url, SHOPIFY_ADAPTER)["reason"], "destination_denied")
            connect.assert_not_called()

    def test_an_unlisted_shop_gets_the_same_checks_and_only_the_platform_photos(self):
        url = "https://shop.example.com/products/synthetic?variant=1001"
        result = self.exact(variant(), url + "&srsltid=synthetic&gclid=synthetic", preview=True)
        self.assertEqual((result["status"], result["offer"]["price"], result["image_url"]), ("ok", "249.90", PICTURE))
        validate_result(result, shop="shop.example.com")
        self.assertEqual(self.exact(variant(price=money("9.9", "EUR")), url)["reason"], "offer_unverified")
        self.assertIsNone(image_url("shop.example.com", "https://shop.example.com/cdn/shop/files/synthetic.png"))
        self.assertEqual(set(IMAGE_HOSTS), set(ADAPTERS))
        with patch.object(wishlist_fetch.socket, "getaddrinfo",
                          return_value=[(2, 1, 6, "", ("100.64.0.1", 443))]), patch.object(wishlist_fetch.socket, "socket") as raw:
            self.assertEqual(fetch(url, SHOPIFY_ADAPTER)["reason"], "destination_denied")
            raw.assert_not_called()

    def test_barcode_search_returns_only_the_variant_with_the_same_barcode(self):
        def found(handle, *variants):
            return {"handle": handle, "variants": {"nodes": [
                {"id": shopify.VARIANT_ID + number, "barcode": barcode} for number, barcode in variants]}}
        reply = (200, {}, {"data": {"search": {"nodes": [found("other", ("1", None)), found("match", ("2", "0"), ("3", BARCODE))]}}})
        with self.answers(reply, reply, reply) as (clients, _):
            for query in (BARCODE, "0" + BARCODE):
                self.assertEqual(catalog("roborock.cz", query), {
                    "http_status": 200, "retry_after": 0, "urls": ["https://roborock.cz/products/match?variant=3"]})
            self.assertEqual(json.loads(clients[0].request.call_args.kwargs["body"])["variables"], {"query": BARCODE, "first": 3})
            self.assertEqual(catalog("www.fabini.cz", "synthetic pan")["urls"],
                             ["https://www.fabini.cz/products/other", "https://www.fabini.cz/products/match"])
        with self.answers((429, {"Retry-After": "60"}, b""), (200, {}, {"data": {"search": None}})):
            self.assertEqual(catalog("roborock.cz", BARCODE), {"http_status": 429, "retry_after": 60, "urls": None})
            self.assertIsNone(catalog("roborock.cz", BARCODE)["urls"])
        with self.answers() as (_, connect):
            self.assertIsNone(catalog("roborock.cz", "https://other.invalid")["urls"])
            self.assertIsNone(catalog("shop.example.com", BARCODE)["urls"])
            connect.assert_not_called()

    def test_photos_and_links_are_limited_to_the_platform_paths(self):
        for shop in SHOPIFY:
            own = f"https://{shop}/cdn/shop/files/synthetic.png?v=100"
            self.assertEqual((image_url(shop, own), image_url(shop, PICTURE)), (own, PICTURE))
            for url in ("https://cdn.shopify.com/synthetic.png", f"https://{shop}/files/synthetic.png",
                        PICTURE.replace("/files/Synthetic", "/theme/Synthetic"), PICTURE.replace("cdn.", "other.")):
                self.assertIsNone(image_url(shop, url))
            self.assertEqual(product_link(shop, "/products/match?_psq=synthetic&variant=123"),
                             f"https://{shop}/products/match?variant=123")
            for url in ("//elsewhere.example/products/invalid", "/products/wrong?new_variant=123"):
                self.assertIsNone(product_link(shop, url))
        self.assertIsNone(image_url("www.momenti.cz", PICTURE))

    def test_api_version_is_renewed_before_shopify_retires_it(self):
        year, month = map(int, shopify.API_VERSION.split("-"))
        self.assertLess(date.today(), date(year + 1, month, 1),
                        "Shopify supports an API version for one year: raise API_VERSION and repeat the live check.")


if __name__ == "__main__":
    unittest.main()
