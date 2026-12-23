"""Synthetic offline checks; real products and captured pages never enter tests."""

from copy import deepcopy
import json
import unittest
from unittest.mock import patch

from scripts.wishlist_discovery import product_link
from scripts.wishlist_extract import MAX_BYTES, extract
from scripts.wishlist_media import image_url

URL = "https://shop.example/products/example?variant=two"


def product(*, url=URL, price="249.90", name="Synthetic product", **offer_extra):
    return {"@type": "Product", "name": name, "sku": "SYNTHETIC-2", "offers": {
        "@type": "Offer", "url": url, "price": price,
        "priceCurrency": "CZK", "availability": "https://schema.org/InStock", **offer_extra,
    }}


def page(records):
    return '<script type="application/ld+json">' + json.dumps(records) + '</script>'


class WishlistExtractTests(unittest.TestCase):
    def test_potten_pannen_binds_price_and_ean_to_the_requested_variant(self):
        url = "https://www.pottenpannen.cz/p/synthetic-black"
        offer = product(url=url)
        del offer["sku"]
        detail = {"productUrl": url, "name": offer["name"], "skuNumber": "A1234", "ean": "0000000000017"}
        script = '<script>const productInfo = {skuId: 12, variantSKUNumber: "", detail: %s};</script>'
        canonical = '<link rel="canonical" href="/p/synthetic-black">'
        html = canonical + page(offer) + script % json.dumps(detail)
        result = extract(html, url + "?recommId=abc", identify=True)
        self.assertEqual((result["offer"]["sku"], result["offer"]["gtin"], result["offer"]["price"]),
                         ("A1234", "0000000000017", "249.90"))
        self.assertEqual(extract(html, url + "?variant=another")["status"], "needs_review")
        for changed in (detail | {"productUrl": url.replace("black", "brown")}, detail | {"name": "Other"}):
            self.assertEqual(extract(canonical + page(offer) + script % json.dumps(changed), url)["status"],
                             "needs_review")
        offer["offers"]["validForMemberTier"] = "members"
        self.assertEqual(extract(canonical + page(offer) + script % json.dumps(detail), url)["reason"],
                         "conditional_offer")
        del offer["offers"]["validForMemberTier"]
        del offer["offers"]["price"]
        offer["offers"]["availability"] = "https://schema.org/SoldOut"
        stock = extract(canonical + page(offer) + script % json.dumps(detail), url)["offer"]
        self.assertEqual((stock["availability"], stock["price"]), ("out_of_stock", None))

    def test_potten_pannen_image_requires_the_exact_sku_and_allowed_cdn_path(self):
        shop = "www.pottenpannen.cz"
        url = f"https://{shop}/p/synthetic-black"
        cdn = "pottenpannen-prod-images-azamdsashedcdrf0.a03.azurefd.net"
        picture = (f"https://{cdn}/PottenPannenPROD/ppmedia/sharedmedia/"
                   "pottenpannencz/pimicsimages/products/a1234/photo.jpg?f=WebP&w=1000&q=85")
        offer = product(url=url)
        detail = {"productUrl": url, "name": offer["name"], "skuNumber": "A1234", "ean": "0000000000017"}
        script = '<script>const productInfo = {skuId: 12, variantSKUNumber: "", detail: %s};</script>'
        other_variant = picture.replace("/a1234/", "/a12345/")
        offer["image"] = [{"@type": "ImageObject", "url": other_variant},
                          {"@type": "ImageObject", "url": picture}]
        result = extract(page(offer) + script % json.dumps(detail), url)
        self.assertEqual(result["image_url"], picture)
        self.assertEqual(image_url(shop, picture), picture)
        for invalid in (picture.replace(cdn, "other.example"), picture.replace("/pottenpannencz/", "/another/"),
                        picture.replace("/a1234/", "/a1234/%2e%2e/a1234/"), picture + "&variant=another"):
            self.assertIsNone(image_url(shop, invalid))
        offer["image"] = {"@type": "ImageObject", "url": other_variant}
        result = extract(page(offer) + script % json.dumps(detail), url)
        self.assertEqual(result["status"], "extracted")
        self.assertNotIn("image_url", result)

    def test_potten_pannen_accepts_explicit_variant_urls_and_verifies_the_selected_sku(self):
        shop = "www.pottenpannen.cz"
        parent = f"https://{shop}/p/synthetic"
        url = parent + "/A1234-V10"
        self.assertEqual(product_link(shop, url + "?recommId=abc"), url)
        self.assertIsNone(product_link(shop, url + "?variant=other"))
        picture = ("https://pottenpannen-prod-images-azamdsashedcdrf0.a03.azurefd.net/"
                   "PottenPannenPROD/ppmedia/sharedmedia/pottenpannencz/pimicsimages/products/a1234/ivory.jpg?f=WebP&w=1000&q=85")
        offer = product(url=url)
        offer["image"] = picture.replace("ivory.jpg", "group.jpg")
        detail = {"productUrl": parent, "name": offer["name"], "skuNumber": "A1234-V10", "ean": "0000000000017",
                  "variants": [{"variantSKUNumber": "A1234-V09", "name": "Other colour",
                                "mainImageThumbnail": offer["image"].replace("w=1000", "w=48")},
                               {"variantSKUNumber": "A1234-V10", "name": offer["name"],
                                "mainImageThumbnail": picture.replace("w=1000", "w=48")}]}
        script = '<script>const productInfo = {skuId: 12, variantSKUNumber: "%s", detail: %s};</script>'
        canonical = '<link rel="canonical" href="/p/synthetic/A1234-V10">'
        selected = script % ("A1234-V10", json.dumps(detail))
        html = canonical + page(offer) + selected
        result = extract(html, url, identify=True)
        self.assertEqual((result["offer"]["sku"], result["offer"]["gtin"], result["offer"]["price"], result["image_url"]),
                         ("A1234-V10", "0000000000017", "249.90", picture))
        for invalid in (html.replace(canonical, ""),
                        canonical + page(product(url=parent + "/A1234-V09")) + selected,
                        canonical + page(offer) + script % ("A1234-V09", json.dumps(detail)),
                        canonical + page(offer) + script % ("A1234-V10", json.dumps(detail | {"skuNumber": "A1234-V09"})),
                        canonical + page(offer) + script % ("A1234-V10", json.dumps(detail | {"productUrl": parent + "-other"}))):
            self.assertEqual(extract(invalid, url)["status"], "needs_review")
        without_selected_image = detail | {"variants": detail["variants"][:1]}
        result = extract(canonical + page(offer) + script % ("A1234-V10", json.dumps(without_selected_image)), url)
        self.assertEqual(result["status"], "extracted")
        self.assertNotIn("image_url", result)

    def test_identity_uses_only_valid_codes_from_the_exact_offer(self):
        code = "0000000000017"
        same = "0000000000024"
        selected = product(gtin13=code)
        other = product(url=URL.replace("two", "one"), gtin13=same)
        self.assertNotIn("gtin", extract(page([other, selected]), URL)["offer"])
        self.assertEqual(extract(page([other, selected]), URL, identify=True)["offer"]["gtin"], code)
        self.assertNotIn("gtin", extract(page([selected, product(gtin13=same)]), URL, identify=True)["offer"])
        self.assertNotIn("gtin", extract(page([product(gtin13="0000000000018")]), URL, identify=True)["offer"])
        group = product() | {"gtin13": code, "offers": [product()["offers"], other["offers"]]}
        self.assertNotIn("gtin", extract(page([group]), URL, identify=True)["offer"])

    def test_exact_variant_and_decimal_price_without_network_or_script_execution(self):
        html = page([product(url=URL.replace("two", "one"), price="1.00"), product()])
        html += '<script>throw new Error("this must not execute");</script>'
        with patch("socket.socket", side_effect=AssertionError("network forbidden")):
            result = extract(html, URL)
        self.assertEqual(result["status"], "extracted")
        self.assertEqual(result["offer"]["price"], "249.90")
        self.assertEqual(result["offer"]["conditions_verification"], "not_verified")
        self.assertEqual(result["model_calls"], 0)

    def test_scoped_microdata_excludes_breadcrumb_and_seller_names(self):
        html = '''<meta itemprop="name" content="Wrong global name">
        <div itemscope itemtype="https://schema.org/Product">
          <meta itemprop="name" content="Synthetic product">
          <meta itemprop="sku" content="SYNTHETIC-2">
          <div itemprop="brand" itemscope itemtype="https://schema.org/Brand">
            <meta itemprop="name" content="Wrong nested name">
          </div>
          <span itemprop="offers" itemscope itemtype="https://schema.org/Offer">
            <meta itemprop="url" content="https://shop.example/products/example?variant=two">
            <meta itemprop="price" content="249.90">
            <meta itemprop="priceCurrency" content="CZK">
            <link itemprop="availability" href="https://schema.org/InStock">
          </span>
        </div>'''
        result = extract(html, URL)
        self.assertEqual(result["status"], "extracted")
        self.assertEqual(result["offer"]["name"], "Synthetic product")
        self.assertEqual(result["evidence"], ["microdata"])

    def test_recommended_product_is_not_used_as_the_primary_offer(self):
        result = extract(page([product(url="https://shop.example/other", price="1"), product()]), URL)
        self.assertEqual(result["offer"]["price"], "249.90")

    def test_graph_and_duplicate_identical_offers_are_supported(self):
        result = extract(page({"@graph": [product(), deepcopy(product())]}), URL)
        self.assertEqual(result["status"], "extracted")

    def test_missing_variant_identity_or_wrong_canonical_requires_review(self):
        cases = [page(product(url="https://shop.example/products/example")),
                 '<link rel="canonical" href="https://shop.example/other">' + page(product())]
        for html in cases:
            with self.subTest(html=html):
                self.assertEqual(extract(html, URL)["status"], "needs_review")

    def test_image_belongs_to_the_exact_offer_and_is_optional(self):
        url = "https://www.fabini.cz/products/example?variant=two"
        image = "https://cdn.shopify.com/s/files/1/0000/0000/0001/files/variant-two.jpg"
        unrelated = product(url=url.replace("two", "one")) | {"image": "https://cdn.shopify.com/s/files/1/0000/0000/0001/files/variant-one.jpg"}
        matched = product(url=url) | {"image": image}
        self.assertEqual(extract(page([unrelated, matched]), url)["image_url"], image)
        for value in ("https://images.example/variant.jpg", "https://[", "/product.svg"):
            result = extract(page(matched | {"image": value}), url)
            self.assertEqual(result["status"], "extracted")
            self.assertNotIn("image_url", result)
        multiple_offers = matched | {"offers": [matched["offers"], unrelated["offers"]]}
        self.assertNotIn("image_url", extract(page(multiple_offers), url))

    def test_tracking_does_not_remove_variant_identity(self):
        self.assertEqual(extract(page(product()), URL + "&utm_source=synthetic")["status"], "extracted")
        self.assertEqual(extract(page(product()), URL + "&unknown=1")["status"], "needs_review")

    def test_conflicting_exact_offers_are_never_resolved_by_picking_cheapest(self):
        result = extract(page([product(), product(price="200")]), URL)
        self.assertEqual(result["reason"], "conflicting_offers")
        self.assertNotIn("offer", result)

    def test_member_and_quantity_conditions_need_a_shop_adapter(self):
        for condition in ({"validForMemberTier": "https://shop.example/member"},
                          {"eligibleQuantity": {"value": 3}},
                          {"priceSpecification": {"validForMemberTier": "club"}},
                          {"priceSpecification": {"eligibleQuantity": {"value": 2}}}):
            with self.subTest(condition=condition):
                self.assertEqual(extract(page(product(**condition)), URL)["reason"], "conditional_offer")

    def test_formatted_zero_negative_nonfinite_and_overprecise_prices_are_rejected(self):
        for price in ("1 000,00", "0", "-1", "NaN", "Infinity", "1.001", True, None):
            with self.subTest(price=price):
                result = extract(page(product(price=price)), URL)
                self.assertEqual(result["status"], "needs_review")
                self.assertNotIn("offer", result)

    def test_aggregate_price_is_not_an_exact_variant_price(self):
        record = product()
        record["offers"]["@type"] = "AggregateOffer"
        self.assertEqual(extract(page(record), URL)["status"], "needs_review")

    def test_missing_currency_or_availability_is_not_fabricated(self):
        for key in ("priceCurrency", "availability"):
            record = product()
            del record["offers"][key]
            result = extract(page(record), URL)
            self.assertEqual(result["status"], "needs_review")
            self.assertNotIn("offer", result)

    def test_blocked_and_failed_http_responses_are_not_parsed(self):
        for status in (401, 403, 429, 404, 500):
            result = extract(page(product()), URL, http_status=status)
            self.assertEqual(result["status"], "blocked" if status in (401, 403, 429) else "unavailable")
            self.assertNotIn("offer", result)

    def test_invalid_document_limits_and_unsafe_urls_have_fixed_diagnostics(self):
        cases = [(b"\xff", URL), (b"x" * (MAX_BYTES + 1), URL),
                 ('<script type="application/ld+json">PRIVATE_INPUT</script>', URL),
                 (page(product()), "file:///etc/passwd"),
                 (page(product()), "https://user:password@shop.example/products/example"),
                 ("<div>" * 130, URL),
                 ('<div itemscope itemtype="https://schema.org/Product"><meta itemprop="@type" content="x"></div>', URL)]
        for html, url in cases:
            with self.subTest(url=url):
                result = extract(html, url)
                self.assertEqual(result["status"], "needs_review")
                self.assertNotIn("PRIVATE_INPUT", json.dumps(result))
                self.assertNotIn("password", json.dumps(result))


if __name__ == "__main__":
    unittest.main()
