"""Synthetic pages for Magnum Home, Mironet and the two Homeware shops."""

import unittest

from scripts import wishlist_fetch as fetch
from scripts.wishlist_collection import ADAPTERS
from scripts.wishlist_discovery import links, product_link
from scripts.wishlist_media import image_url
from tests import test_wishlist_fetch
from tests.test_wishlist_extract import page, product

BARCODE = "0000000000017"
MAGNUM_URL = "https://www.magnumhome.cz/synthetic-black"
MIRONET_URL = "https://www.mironet.cz/synthetic-black+dp1001/"
HOMEWARE_URL = "https://www.homeware.cz/synthetic-pans/synthetic-black"
PHOTO = "00000000-0000-4000-8000-000000000001"


def magnum_page(url=MAGNUM_URL, *, display="1 249,90 Kč", stock="Skladem", selected="/synthetic-black", sku="11001",
                name="Synthetic product", old="", photo=PHOTO, **offer_extra):
    record = product(url=url, price=0, name=name, **offer_extra) | {
        "sku": "11001", "image": f"/getmedia/{PHOTO}/synthetic.jpg.aspx?width=2100&ext=.jpg"}
    script = page(record).replace('"price": 0', '"price": 1249.9000')
    return (script * 2 + f'''
      <img data-img="/Magnum/media/static-media/{photo}@w800.jpg">
      <div class="product-detail-content"><h1>{name}</h1>
        <div class="product-detail-info-top-item"><div>EAN</div> <div>{BARCODE}</div></div>
        <div class="product-variants-item active" data-url="{selected}"></div>
        <div class="product-variants-item" data-url="/synthetic-white"></div>
        <div class="product-detail-cart-prices">
          <div class="product-detail-stock"><span class="product-detail-stock-btn">{stock}</span></div>
          {old}<div class="price-normal">{display}</div><div class="price-euro-normal">49,90 €</div>
        </div><input type="hidden" name="skuId" value="{sku}">
      </div><div class="price-normal">99 Kč</div>''').encode()


def mironet_page(url=MIRONET_URL, *, display="250 Kč", code="5001", title="Synthetic product", photo="5001", **offer_extra):
    record = product(url=url, price="250", name="Synthetic product / black / 24 cm", **offer_extra) | {
        "sku": "5001", "image": [f"https://www.mironet.cz/Foto/s4/{photo}.webp"]}
    return (f'<link rel="canonical" href="{url}">' + page(record) + f'''
      <div class="produkt_name"><h1>{title}</h1></div>
      <div class="product_nakupni_udaje"><span class="product_dph">{display}</span>
        <span class="product_bezdph">207 Kč bez DPH</span>
        <div class="fixed"><span class="product_dph">{display}</span></div></div>
      <span id="copyTarget">{code}</span><span class="product_dph">99 Kč</span>''').encode()


def homeware_page(url=HOMEWARE_URL, *, stock="Skladem", display=" 1249 Kč", former="", extra="", photo="synthetic-black.jpg"):
    host = url.split("/")[2]

    def price(amount):
        return (f"<td><span class='price_without_vat'><strong> 1032 Kč</strong> <span class='vat'>bez DPH</span></span>"
                f"<span class='price_with_vat'><strong class='cena'>{amount}</strong> <span class='vat'>vč. DPH</span></span></td>")

    old = f"<tr><td>Původní cena:</td>{price(former)}</tr>" if former else ""
    final = f"<tr class='final-price'><td>Naše cena: </td>{price(display)}</tr>" if display else ""
    return f'''<meta property="og:url" content="{url}">
      <meta property="og:image" content="https://{host}/images/sklady/1_synthetic-black.jpg">
      <div class='podrob_polozka'><div id='lb_foto'><img src='/images/sklady/2_{photo}'></div>
      <form id='pridej_polozku'><h1>Syntetická pánev – černá</h1><table>
        <tr><td>Dostupnost:</td><td><span>{stock}</span></td></tr>{old}{final}
        <tr><td>Doprava od:</td><td>89 Kč</td></tr></table>
        <input type='hidden' name='IDZ' value='1001'>{extra}</form></div>
      <span class='price_with_vat'><strong class='cena'>99 Kč</strong> <span class='vat'>vč. DPH</span></span>'''.encode("cp1250")


class KitchenShopTests(unittest.TestCase):
    responses = test_wishlist_fetch.FetchTests.responses

    def read(self, url, body, **options):
        with self.responses((200, {"Content-Type": "text/html"}, body)):
            return fetch.fetch(url, ADAPTERS[url.split("/")[2]], **options)

    def test_preview_and_collection_read_the_exact_offer(self):
        cases = ((MAGNUM_URL, magnum_page(), "11001", "1249.90", "in_stock",
                  f"https://www.magnumhome.cz/Magnum/media/static-media/{PHOTO}@w800.jpg"),
                 (MIRONET_URL, mironet_page(), "5001", "250.00", "in_stock", "https://www.mironet.cz/Foto/s4/5001.webp"),
                 (HOMEWARE_URL, homeware_page(), "1001", "1249.00", "in_stock",
                  "https://www.homeware.cz/images/sklady/2_synthetic-black.jpg"))
        ek = HOMEWARE_URL.replace("homeware", "ekitchenaid")
        cases += ((ek, homeware_page(ek, stock="Na objednávku"), "1001", "1249.00", "backorder",
                   "https://www.ekitchenaid.cz/images/sklady/2_synthetic-black.jpg"),)
        for url, body, sku, price, stock, picture in cases:
            for preview in (True, False):
                with self.subTest(url=url, preview=preview):
                    result = self.read(url, body, preview=preview, identify=True)
                    self.assertEqual(result["status"], "ok", result)
                    self.assertEqual([result["offer"][key] for key in ("sku", "price", "currency", "availability")],
                                     [sku, price, "CZK", stock])
                    self.assertEqual(result["image_url"], picture)
                    self.assertEqual(result.get("gtin"), BARCODE if url == MAGNUM_URL else None)
        self.assertEqual(self.read(HOMEWARE_URL, homeware_page())["offer"]["name"], "Syntetická pánev – černá")
        # The displayed title is shorter than the structured name with its parameters.
        self.assertEqual(self.read(MIRONET_URL, mironet_page())["offer"]["name"], "Synthetic product")

    def test_another_variant_price_or_condition_is_not_accepted(self):
        cases = {
            MAGNUM_URL: (magnum_page(MAGNUM_URL.replace("black", "white")), magnum_page(selected="/synthetic-white"),
                         magnum_page(sku="11002"), magnum_page(display="999 Kč"), magnum_page(stock="Nedostupné"),
                         magnum_page(priceCurrency="EUR"), magnum_page(validForMemberTier="Club"),
                         magnum_page().replace(b"<h1>Synthetic", b"<h1>Other"),
                         magnum_page().replace(b'class="price-normal">1', b'hidden class="price-normal">1')),
            MIRONET_URL: (mironet_page(MIRONET_URL.replace("1001", "1002")), mironet_page(display="199 Kč"),
                          mironet_page(code="5002"), mironet_page(title="Other"), mironet_page(priceCurrency="EUR"),
                          mironet_page(eligibleQuantity={"minValue": 2}), mironet_page() + page(product()).encode(),
                          # Unpacked goods have no structured offer.
                          mironet_page().replace(b"application/ld+json", b"text/plain")),
            HOMEWARE_URL: (homeware_page(HOMEWARE_URL.replace("black", "white")), homeware_page(stock="Neznámý stav"),
                           homeware_page(display=""), homeware_page(display="od 1249 Kč"),
                           homeware_page(extra="<select name='size'></select>"),
                           homeware_page().replace("vč. DPH".encode("cp1250"), b"bez DPH"),
                           homeware_page() + homeware_page()),
        }
        for url, bodies in cases.items():
            for index, body in enumerate(bodies):
                with self.subTest(url=url, index=index):
                    self.assertEqual(self.read(url, body)["reason"], "offer_unverified")

    def test_sold_out_offers_keep_a_stated_price_or_report_stock_alone(self):
        sold_out = magnum_page(stock="Nedostupné", availability="https://schema.org/OutOfStock")
        for url, body, price in ((MAGNUM_URL, sold_out, "1249.90"),
                                 (HOMEWARE_URL, homeware_page(stock="Vyprodáno"), "1249.00"),
                                 (HOMEWARE_URL, homeware_page(stock="Vyprodáno", display=""), None)):
            result = self.read(url, body)
            self.assertEqual((result["offer"]["availability"], result["offer"]["price"]), ("out_of_stock", price))
            self.assertEqual(result["reason"], "structured_offer_candidate" if price else "source_out_of_stock")

    def test_original_price_is_optional_and_must_exceed_the_current_one(self):
        def old(amount):
            return f'<div class="price-old"><span class="line-through">{amount}</span></div>'

        for url, body, expected in (
                (MAGNUM_URL, magnum_page(old=old("1&nbsp;690 Kč")), "1690.00"), (MAGNUM_URL, magnum_page(old=old("990 Kč")), None),
                (HOMEWARE_URL, homeware_page(former=" <strike>1690</strike> Kč"), "1690.00"),
                (HOMEWARE_URL, homeware_page(former=" <strike>990</strike> Kč"), None),
                (HOMEWARE_URL, homeware_page(former="dle domluvy"), None)):
            result = self.read(url, body)
            self.assertEqual(result["status"], "ok", result)
            self.assertEqual(result.get("original_price"), expected)

    def test_outlet_piece_does_not_offer_the_barcode_of_the_new_product(self):
        url = MAGNUM_URL + "-outlet"
        body = magnum_page(url, selected="/synthetic-black-outlet", name="Synthetic product (OUTLET)")
        result = self.read(url, body, identify=True)
        self.assertEqual(result["offer"]["price"], "1249.90")
        self.assertNotIn("gtin", result)

    def test_photo_of_another_product_is_left_out(self):
        for url, body in ((MAGNUM_URL, magnum_page(photo=PHOTO.replace("1", "2"))), (MIRONET_URL, mironet_page(photo="5002")),
                          (HOMEWARE_URL, homeware_page(photo="synthetic-white.jpg"))):
            result = self.read(url, body)
            self.assertEqual(result["status"], "ok", result)
            self.assertNotIn("image_url", result)
        for shop, path in (("www.magnumhome.cz", "/getmedia/x/photo.jpg"), ("www.mironet.cz", "/Foto/s4/5001.webp?x=1"),
                           ("www.homeware.cz", "/images/sklady/%2e%2e/2_x.jpg")):
            self.assertIsNone(image_url(shop, f"https://{shop}{path}"))

    def test_only_direct_product_links_are_requested_and_refusals_defer_the_shop(self):
        for url in (MAGNUM_URL + "?variant=1", "https://www.mironet.cz/synthetic+c100/", HOMEWARE_URL + "?vypis=diskuse",
                    "https://www.homeware.cz/synthetic-pans/", "https://www.ekitchenaid.cz/scripts/hledej.php"):
            with self.subTest(url=url):
                host = url.split("/")[2]
                self.assertIsNone(product_link(host, url))
                self.assertEqual(fetch.fetch(url, ADAPTERS[host])["reason"], "destination_denied")
        for url in (MAGNUM_URL, MIRONET_URL, HOMEWARE_URL):
            for status in (429, 503):
                with self.responses((status, {"Retry-After": "90"}, b"")):
                    self.assertEqual(fetch.fetch(url, ADAPTERS[url.split("/")[2]])["retry_after"], 90)

    def test_magnum_catalog_uses_only_product_tiles_for_the_requested_search(self):
        body = f'''<a class="product-item-link" href="/outside"></a><main><h1>Vyhledávání {BARCODE}</h1>
          <a class="product-item-link" href="/synthetic-black"></a><a href="/account"></a>
          <a class="product-item-link" href="/synthetic-white?variant=1"></a>
          <a class="product-item-link" href="https://other.example/synthetic"></a></main>'''.encode()
        self.assertEqual(links("www.magnumhome.cz", body, BARCODE), [MAGNUM_URL])
        with self.assertRaises(ValueError):
            links("www.magnumhome.cz", body, "0000000000024")


if __name__ == "__main__":
    unittest.main()
