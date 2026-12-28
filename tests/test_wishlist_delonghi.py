"""Synthetic pages for the Czech De'Longhi store."""

import json
import unittest

from scripts import wishlist_fetch as fetch
from scripts.wishlist_discovery import product_link
from scripts.wishlist_extract import identity
from scripts.wishlist_media import image_url
from tests import test_wishlist_fetch

HOST = "www.delonghi.com"
PID = "0100000001"
BARCODE = "0000000000017"
URL = f"https://{HOST}/cs-cz/p/synthetic-black/TEST1.B+EX%3A2.html?pid={PID}"
STOCK = {"orderable": True, "backorderable": False, "preorderable": False, "stockLevel": 5}
SOLD_OUT = STOCK | {"orderable": False, "stockLevel": 0}


def delonghi_page(url=URL, *, pid=PID, name="Syntetický kávovar TEST1.B EX:2 EX:2", price=1249.9, stated="InStock",
                  inventory=STOCK, display="1\N{NO-BREAK SPACE}249,90", former="", offer=None, **record):
    structured = {"@type": "Offer", "url": url, "priceCurrency": "CZK", "price": price,
                  "availability": f"https://schema.org/{stated}"} | (offer or {})
    product = {"@type": "Product", "name": name, "offers": structured, "image": {
        "@type": "ImageObject", "contentUrl": "https://dam.delonghi.com/600x600/assets/1001"}}
    data = {"id": pid, "ean": BARCODE, "currency": "CZK", "price": price, "inventory": inventory, "minOrderQuantity": 1,
            "tieredPrices": [{"price": 1690, "quantity": 1}, {"price": price, "quantity": 1}],
            "c_isSecondChoice": False, "c_isSubscription": "false"} | record
    state = {"__PRELOADED_STATE__": {"__reactQuery": {"queries": [
        {"state": {"data": data}}, {"state": {"data": {"id": "0100000002", "inventory": STOCK}}}, {"state": {"data": None}}]}}}
    crossed = "".join(f'<s aria-label="původní cena {amount} Kč"></s>' for amount in former.split("|") if amount)
    return f'''<link rel="canonical" href="{url}"><h1>Syntetický, černá</h1>
      <script type="application/ld+json">{json.dumps({"@type": "WebPage", "url": url})}</script>
      <script type="application/ld+json">{json.dumps(product)}</script>
      <span aria-label="aktuální cena {display} Kč">{display} Kč</span>{crossed}
      <script id="mobify-data" type="application/json">{json.dumps(state)}</script>'''.encode()


class DelonghiTests(unittest.TestCase):
    responses = test_wishlist_fetch.FetchTests.responses

    def read(self, body, url=URL, **options):
        with self.responses((200, {"Content-Type": "text/html"}, body)):
            return fetch.fetch(url, fetch.DELONGHI_ADAPTER, **options)

    def test_preview_and_collection_read_the_exact_variant(self):
        for preview in (True, False):
            result = self.read(delonghi_page(former="1 690,00"), preview=preview, identify=True)
            self.assertEqual(result["status"], "ok", result)
            self.assertEqual(result["offer"], {
                "name": "Syntetický kávovar TEST1.B", "sku": PID, "price": "1249.90", "currency": "CZK",
                "availability": "in_stock", "conditions_verification": "not_verified"})
            self.assertEqual((result["gtin"], result["original_price"]), (BARCODE, "1690.00"))
            self.assertEqual(result["image_url"], "https://dam.delonghi.com/600x600/assets/1001")

    def test_another_variant_price_or_condition_is_not_accepted(self):
        page = delonghi_page()
        bodies = (delonghi_page(URL.replace(PID, "0100000002")), delonghi_page(pid="0100000003"),
                  delonghi_page(display="999,00"), delonghi_page(offer={"price": 999}),
                  delonghi_page(offer={"priceCurrency": "EUR"}), delonghi_page(currency="EUR"),
                  delonghi_page(minOrderQuantity=2), delonghi_page(c_isSubscription="true"),
                  delonghi_page(inventory=SOLD_OUT), delonghi_page(stated="OutOfStock"),
                  delonghi_page(inventory=STOCK | {"stockLevel": 0}), delonghi_page(inventory=None),
                  page + page, page.replace(b"mobify-data", b"other"), page.replace(b"<span aria", b"<span hidden aria"))
        for index, body in enumerate(bodies):
            with self.subTest(index=index):
                self.assertEqual(self.read(body)["reason"], "offer_unverified")

    def test_stock_follows_the_product_record(self):
        waiting = STOCK | {"stockLevel": 0, "backorderable": True}
        for stated, inventory, expected in (("OutOfStock", SOLD_OUT, "out_of_stock"), ("InStock", waiting, "preorder")):
            offer = self.read(delonghi_page(stated=stated, inventory=inventory))["offer"]
            self.assertEqual((offer["availability"], offer["price"]), (expected, "1249.90"))

    def test_original_price_must_belong_to_this_product(self):
        for former, expected in (("1 690,00|1 880,00", "1690.00"), ("1 880,00", None), ("990,00", None), ("dohodou", None)):
            result = self.read(delonghi_page(former=former))
            self.assertEqual(result["status"], "ok", result)
            self.assertEqual(result.get("original_price"), expected)

    def test_refurbished_piece_is_named_and_offers_no_barcode(self):
        result = self.read(delonghi_page(c_isSecondChoice=True), identify=True)
        self.assertEqual(result["offer"]["name"], "Syntetický kávovar TEST1.B (repasované)")
        self.assertNotIn("gtin", result)

    def test_displayed_title_replaces_a_missing_structured_name(self):
        self.assertEqual(self.read(delonghi_page(name=None))["offer"]["name"], "Syntetický, černá")

    def test_redirect_may_change_the_words_but_not_the_product_number(self):
        short = f"https://{HOST}/cs-cz/p/TEST1_sp.html?pid={PID}"
        self.assertEqual(identity(short), identity(URL + "&utm_source=synthetic&from=menu"))
        self.assertEqual(product_link(HOST, short + "&gclid=1"), short)
        target = URL.removeprefix(f"https://{HOST}")
        with self.responses((301, {"Location": target}, b""), (200, {"Content-Type": "text/html"}, delonghi_page())):
            self.assertEqual(fetch.fetch(short, fetch.DELONGHI_ADAPTER)["status"], "ok")
        with self.responses((301, {"Location": target.replace(PID, "0100000002")}, b"")):
            self.assertEqual(fetch.fetch(short, fetch.DELONGHI_ADAPTER)["reason"], "redirect_denied")

    def test_only_czech_product_links_are_requested_and_refusals_defer_the_shop(self):
        for url in (URL.replace("cs-cz", "de-de"), URL.split("?")[0], URL + "&pid=0100000002",
                    f"https://{HOST}/cs-cz/c/kava?pid={PID}", f"https://{HOST}/cs-cz/p/a/b/c.html?pid={PID}"):
            with self.subTest(url=url):
                self.assertIsNone(product_link(HOST, url))
                self.assertEqual(fetch.fetch(url, fetch.DELONGHI_ADAPTER)["reason"], "destination_denied")
        for status in (403, 429, 503):
            with self.responses((status, {"Retry-After": "90"}, b"")):
                self.assertEqual(fetch.fetch(URL, fetch.DELONGHI_ADAPTER)["retry_after"], 90)
        for path in ("/600x600/assets/1001?x=1", "/other/1001", "/600x600/assets/%2e%2e"):
            self.assertIsNone(image_url(HOST, "https://dam.delonghi.com" + path))


if __name__ == "__main__":
    unittest.main()
