"""W3 public destinations, bounded HTTP and shop-specific synthetic extraction."""

import asyncio
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
import hashlib
from html import escape
import gzip
import io
import json
import os
import socket
import struct
import sys
import unittest
from unittest.mock import Mock, patch

from scripts import wishlist_alza_history as alza_history, wishlist_fetch as fetch
from scripts.wishlist_collector import run_fetch
from tests.test_wishlist_extract import page, product

URL = "https://www.momenti.cz/synthetic/?variant=two"
ADAPTER = "momenti-microdata-v1"
VILGAIN = "https://vilgain.cz/synthetic"
VILGAIN_VARIANT = VILGAIN + "/small-10001"
FLAMARO_URL = "https://www.flamaro.cz/synthetic-black.html"


def flamaro_page(url=FLAMARO_URL, *, sku="SYNTHETIC-2", display="249,90 Kč", stock="skladem",
                 manufacturer_fields=None, **offer_extra):
    record = product(url=url, **offer_extra)
    del record["sku"]
    record.update({"productID": "SYNTHETIC-2", **(manufacturer_fields or {})})
    del record["offers"]["url"]
    if record["offers"]["availability"] is None:
        del record["offers"]["availability"]
    image = "/files/products_images/large/s/synthetic%2C_black.jpg"
    original = image.replace("/large/", "/xlarge/")
    prices = f'<strong>{display}</strong>' if display else ""
    return (f'<link rel="canonical" href="{url}"><meta property="og:url" content="{url}">'
            f'<meta property="og:image" content="https://www.flamaro.cz{original}">' + page(record) + f'''
      <section class="product-detail js-product-detail">
        <h1>Synthetic product</h1>
        <a data-fancybox="gallery[]" data-caption="Synthetic product" href="{original}"><img src="{image}"></a>
        <div class="code"><strong>Kód:</strong> {sku}</div>
        <a href="/synthetic-white.html">Other variant, 199 Kč</a>
        <form class="order popup_insert">
          <div class="prices"><s>399 Kč</s>{prices}<small>Včetně DPH</small></div>
          <strong class="availability"><span>{stock}</span></strong>
        </form>
      </section>
      <aside><div class="prices"><strong>99 Kč</strong></div></aside>''').encode()


def vilgain_page(*, offers=None, price="249,90 Kč", selected="/synthetic/small-10001",
                 watch=False, dropdown=False, picture=None, sku="10001"):
    if offers is None:
        offers = [product(url=VILGAIN_VARIANT)["offers"],
                  product(url=VILGAIN + "/large-10002", price="399")["offers"]]
    offers = [{"itemCondition": "https://schema.org/NewCondition", **offer} for offer in offers]
    record = product() | {"url": VILGAIN, "offers": {"@type": "AggregateOffer", "offers": offers}}
    data = escape(json.dumps({"history": {"redirect": None, "url": selected}}), quote=True)
    price_html = f'<span class="c-variant-picker-item__price--main">{price}</span>' if price else ""
    control = "watchdog__button" if watch else "buycontrol-cart"
    if dropdown:
        picker = f'''<div hidden id="chooseVariant-variant-template-{sku}">{price_html}</div>
          <select data-variant-select-parent="group" data-input-sync-init>
            <option value="{sku}" selected data-custom-properties="{data}">Small</option></select>'''
    else:
        picker = f'''<label><input type="radio" value="{sku}" data-variant-select-parent="group"
          checked data-input-sync-init data-custom-properties="{data}">
          <s>799 Kč</s>{price_html}</label>'''
    metadata = (f'<meta property="og:title" content="Synthetic small">'
                f'<meta property="og:image" content="{picture}">') if picture else ""
    return (page(record) + f'''<link rel="canonical" href="{VILGAIN}">{metadata}
      <div id="snippet--chooseVariant">{picker}</div>
      <div id="snippet-chooseVariant-buyVariant-{sku}">
        <button class="{control}">Action: Synthetic small</button></div>''').encode()


ALZA_REFUSED = (403, {"Content-Type": "text/html"}, b"")


def shoptet_page(url):
    return f'''<meta itemprop="price" content="1.00">
    <main itemscope itemtype="https://schema.org/Product">
      <meta itemprop="name" content="Synthetic shop item">
      <link itemprop="url" href="{url}">
      <meta itemprop="sku" content="SYNTHETIC-SHOP-1">
      <meta itemprop="image" content="https://cdn.myshoptet.com/usr/www.ifantazie.cz/user/shop/big/synthetic.jpg">
      <div itemprop="offers" itemscope itemtype="https://schema.org/Offer">
        <link itemprop="url" href="{url}">
        <meta itemprop="price" content="249.90">
        <meta itemprop="priceCurrency" content="CZK">
        <link itemprop="availability" href="https://schema.org/InStock">
        <link itemprop="itemCondition" href="https://schema.org/NewCondition">
        <div itemprop="shippingDetails" itemscope itemtype="https://schema.org/OfferShippingDetails">
          <div itemprop="shippingRate" itemscope itemtype="https://schema.org/MonetaryAmount">
            <meta itemprop="value" content="99.00">
            <meta itemprop="currency" content="CZK">
          </div>
        </div>
      </div>
    </main>'''.encode()


def conditional_page(name):
    return shoptet_page(URL).replace(b'<meta itemprop="price" content="249.90">',
                                     b'<meta itemprop="price" content="249.90"><meta itemprop="%s" content="3">' % name.encode())


def kulina_item(url, *, sku="SYNTHETIC-24", price="1249,90", delivery="0", ean="0000000000017", extra=""):
    return f'''<SHOPITEM><ITEM_ID>{sku}</ITEM_ID><PRODUCTNAME>Synthetic pan</PRODUCTNAME>
      <URL>{url}</URL><PRICE_VAT>{price}</PRICE_VAT><DELIVERY_DATE>{delivery}</DELIVERY_DATE><EAN>{ean}</EAN>
      <DELIVERY><DELIVERY_PRICE>89</DELIVERY_PRICE></DELIVERY>{extra}</SHOPITEM>'''


def kulina_feed(*items):
    return ("<SHOP>" + "".join(items) + "</SHOP>").encode()


def kulina_page(url, *, visible_price="249,90 Kč"):
    html = shoptet_page(url).replace(b"<main itemscope", b'<main class="p-detail" itemscope')
    variant = b'<meta itemprop="gtin13" content="0000000000017">'
    prices = f'''<div class="p-final-price-wrapper">
        <s>399 Kč</s><span class="price-final-holder">{visible_price}</span>
        <span hidden class="price-final-holder">199 Kč</span>
      </div>'''.encode()
    return f'<link rel="canonical" href="{url}">'.encode() + html.replace(b"</main>", variant + prices + b"</main>")


def datart_page(url, *, display="1&nbsp;249,90 Kč", sku="SYNTHETIC-1", barcode="0000000000017",
                availability="InStock", stock_class="state-inStock", **offer_fields):
    record = product(url=url, price="1249.90") | {"@id": url, "mainEntityOfPage": url, "sku": sku,
                                                 "gtin": barcode, "image": "https://image.datart.cz/foto/800/1/2/3/product_123.jpg"}
    record["offers"].update(itemCondition="NewCondition", availability=availability, **offer_fields)
    if display is None:
        record["offers"].pop("price")
        price_html = ""
    else:
        price_html = f'<div data-qa="actual-price"><span class="sr-only">Cena s DPH: </span>{display}</div>'
    return f'''<link rel="canonical" href="{url}">
    <script type="application/ld+json" id="product-detail-micro-data">{json.dumps(record)}</script>
    <main class="product-detail-essential">
      <h1 class="product-detail-title" data-match="{sku}" data-ean="{barcode}">Synthetic product</h1>
      <img data-qa="product-gallery-main-image" src="https://image.datart.cz/foto/500/1/2/3/product_123.jpg">
      <div class="js-product-availability-state {stock_class}"></div>
      <s>1 399 Kč</s>{price_html}
      <div hidden data-qa="actual-price">999 Kč</div>
    </main>
    <div data-qa="actual-price">199 Kč</div>'''.encode()


def alza_page(records, *, display="249,90", classes="ads-pb--basic", extra=""):
    return (page(records) + f'''<div data-testid="price-primary">
      <span data-slot="pb-wrapper" class="ads-pb {classes}">
        {extra}<span data-slot="pb-price">{display}</span>
        <span class="strike-price">999,-</span><span>bez DPH 206,-</span>
      </span></div>''').encode()


class FetchTests(unittest.TestCase):
    def test_special_private_and_tunnel_destinations_are_denied(self):
        for address in ("127.0.0.1", "10.0.0.1", "172.16.0.1", "192.168.0.1", "169.254.169.254",
                        "100.64.0.1", "0.0.0.0", "224.0.0.1", "255.255.255.255", "::1", "fe80::1",
                        "fc00::1", "ff02::1", "::ffff:8.8.8.8", "64:ff9b::a00:1", "2002:0808:0808::1",
                        "2001::1", "fe80::1%eth0"):
            with self.subTest(address=address):
                self.assertFalse(fetch.public_address(address))
        for address in ("8.8.8.8", "1.1.1.1", "2606:4700:4700::1111"):
            self.assertTrue(fetch.public_address(address))

    def test_entire_dns_answer_must_be_public(self):
        public = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("8.8.8.8", 443))
        private = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("10.0.0.1", 443))
        for answers in ([], [private], [public, private], [public] * 33):
            with self.subTest(answers=answers), patch.object(socket, "getaddrinfo", return_value=answers):
                with self.assertRaises(fetch.FetchError):
                    fetch.resolve("shop.example")
        with patch.object(socket, "getaddrinfo", return_value=[public]):
            self.assertEqual(fetch.resolve("shop.example"), public)

    def test_connect_pins_checked_ip_but_tls_checks_original_hostname(self):
        endpoint = ("8.8.8.8", 443)
        raw, context = Mock(), Mock()
        raw.getpeername.return_value = endpoint
        answer = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", endpoint)
        with patch.object(socket, "getaddrinfo", return_value=[answer]) as resolver, \
                patch.object(socket, "socket", return_value=raw), \
                patch.object(fetch.ssl, "create_default_context", return_value=context):
            client = fetch.connection("shop.example")
            raw.connect.assert_called_once_with(endpoint)
            resolver.assert_called_once()
            context.wrap_socket.assert_called_once_with(raw, server_hostname="shop.example")
            self.assertIs(client.sock, context.wrap_socket.return_value)
            self.assertEqual(client.host, "shop.example")
            client.close()

    @contextmanager
    def responses(self, *responses):
        clients = []
        for status, headers, body in responses:
            response = Mock()
            response.status = status
            response.getheader.side_effect = lambda key, default=None, headers=headers: headers.get(key, default)
            response.getheaders.return_value = list(headers.items())
            response.read.side_effect = lambda size, body=body: body[:size]
            client = Mock()
            client.getresponse.return_value = response
            clients.append(client)
        with patch.object(fetch, "connection", side_effect=clients) as connect:
            yield clients, connect

    def test_alza_history_worker_sends_only_the_bound_public_variant_and_rejects_a_mismatch(self):
        product_url = "https://www.alza.cz/maxi/synthetic-d100000000.htm"
        today = datetime.now(UTC).date().isoformat()
        picture = "https://image.alza.cz/products/SYN-1/SYN-1.jpg"
        metadata = {"itemId": "100000000", "name": "Synthetic product", "imageUrl": picture}
        body = {"metadata": metadata, "data": {"currentPrice": [{"x": today + "T00:00:00.000Z", "y": 249.90}]}}
        with self.responses(ALZA_REFUSED, (200, {"Content-Type": "application/json"}, json.dumps(body).encode())) as (clients, connect):
            result = fetch.fetch(product_url + "?utm_source=private-tracking", alza_history.ADAPTER)
            self.assertEqual(result["history"], [[today, "249.90"]])
            self.assertEqual(result["offer"]["availability"], "unknown")
            self.assertEqual(result["image_url"], picture)
            self.assertEqual([call.args[0] for call in connect.call_args_list], ["www.alza.cz", "api.hlidacshopu.cz"])
            self.assertNotIn("private-tracking", clients[1].request.call_args.args[1])
            self.assertIn("%2Fmaxi%2Fsynthetic-d100000000.htm", clients[1].request.call_args.args[1])
        with self.responses(ALZA_REFUSED, (200, {"Content-Type": "application/json"}, json.dumps(body).encode())):
            self.assertEqual(fetch.fetch(product_url, alza_history.ADAPTER, preview=True)["image_url"], picture)
        for unsafe in (None, {"url": picture}, "https://example.test/products/SYN-1/SYN-1.jpg",
                       "https://www.alza.cz/products/SYN-1/SYN-1.jpg", "https://image.alza.cz/logo.jpg",
                       picture.replace(".jpg", ".svg"), picture + "?other=1"):
            with self.subTest(image=unsafe):
                metadata["imageUrl"] = unsafe
                with self.responses(ALZA_REFUSED, (200, {"Content-Type": "application/json"}, json.dumps(body).encode())):
                    result = fetch.fetch(product_url, alza_history.ADAPTER, preview=True)
                    self.assertEqual(result["offer"]["price"], "249.90")
                    self.assertNotIn("image_url", result)
        metadata["itemId"] = "100000001"
        metadata["imageUrl"] = picture
        with self.responses(ALZA_REFUSED, (200, {"Content-Type": "application/json"}, json.dumps(body).encode())):
            self.assertEqual(fetch.fetch(product_url, alza_history.ADAPTER)["reason"], "offer_unverified")
        with self.responses() as (_, connect):
            self.assertEqual(fetch.fetch(product_url + "?variant=other", alza_history.ADAPTER)["reason"], "offer_unverified")
            connect.assert_not_called()

    def test_alza_history_accepts_a_single_dq_catalog_variant(self):
        url = "https://www.alza.cz/sport/synthetic?dq=100000001"
        today = datetime.now(UTC).date().isoformat()
        body = {"metadata": {"itemId": "100000001", "name": "Synthetic variant"},
                "data": {"currentPrice": [{"x": today + "T00:00:00.000Z", "y": 199}]}}
        with self.responses(ALZA_REFUSED, (200, {"Content-Type": "application/json"}, json.dumps(body).encode())) as (clients, _):
            result = fetch.fetch(url + "&utm_source=tracking", alza_history.ADAPTER)
            self.assertEqual(result["offer"]["sku"], "100000001")
            self.assertIn("%2Fsport%2Fsynthetic%3Fdq%3D100000001", clients[1].request.call_args.args[1])
            self.assertNotIn("tracking", clients[1].request.call_args.args[1])
        for locator in (url + "&dq=100000002", url + "&variant=other", url.replace("dq=1", "dq=0")):
            with self.subTest(locator=locator), self.responses() as (_, connect):
                self.assertEqual(fetch.fetch(locator, alza_history.ADAPTER)["reason"], "offer_unverified")
                connect.assert_not_called()

    def test_wide_alza_photo_keeps_the_pixel_budget(self):
        url = "https://image.alza.cz/products/SYN-1/SYN-1.png"
        for width, height, accepted in ((3040, 1150, True), (3040, 2000, False), (4097, 500, False)):
            body = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + struct.pack(">II", width, height) + b"\0" * 10
            with self.subTest(size=(width, height)), self.responses((200, {"Content-Type": "image/png"}, body)):
                result = fetch.fetch_image("www.alza.cz", url)
                self.assertEqual(result.get("mime") == "image/png", accepted)

    def test_vilgain_preview_and_collection_agree_on_exact_variant(self):
        picture = "https://cdn.vilgain.com/image/product/facebook-preview/00000000-0000-0000-0000-000000000001?v=100"
        adapter = fetch.VILGAIN_ADAPTER
        with self.responses((200, {"Content-Type": "text/html"}, vilgain_page())):
            result = fetch.fetch(VILGAIN, adapter, preview=True)
            self.assertEqual(result["variant_url"], VILGAIN_VARIANT)
            self.assertEqual((result["offer"]["sku"], result["offer"]["price"]), ("10001", "249.90"))
        with self.responses((200, {"Content-Type": "text/html"}, vilgain_page(dropdown=True, picture=picture))):
            result = fetch.fetch(VILGAIN_VARIANT, adapter)
            self.assertEqual(result["offer"]["availability"], "in_stock")
            self.assertEqual(result["image_url"], picture)
            self.assertNotIn("variant_url", result)

    def test_vilgain_stock_without_a_price_and_rejects_conflicting_evidence(self):
        adapter = fetch.VILGAIN_ADAPTER
        other = product(url=VILGAIN + "/large-10002")["offers"]
        with self.responses((200, {"Content-Type": "text/html"}, vilgain_page(offers=[other], watch=True, price=""))):
            result = fetch.fetch(VILGAIN_VARIANT, adapter)
            self.assertEqual(result["reason"], "source_out_of_stock")
            self.assertIsNone(result["offer"]["price"])
        conditional = product(url=VILGAIN_VARIANT)["offers"] | {"eligibleQuantity": {"minValue": 2}}
        for html in (vilgain_page(offers=[other]), vilgain_page(price="99 Kč"), vilgain_page(watch=True),
                     vilgain_page(offers=[conditional]), vilgain_page(selected="/synthetic/large-10002")):
            with self.responses((200, {"Content-Type": "text/html"}, html)):
                self.assertEqual(fetch.fetch(VILGAIN_VARIANT, adapter)["reason"], "offer_unverified")
        for url in ("https://vilgain.cz/", VILGAIN_VARIANT + "?do=add"):
            with self.responses() as (_, connect):
                self.assertEqual(fetch.fetch(url, adapter)["reason"], "offer_unverified")
                connect.assert_not_called()

    def test_vilgain_multipack_matches_the_displayed_total_without_counting_tooltip_text(self):
        url = VILGAIN + "/4x10001"
        single = product(url=VILGAIN_VARIANT, price="41")["offers"]
        pack = product(url=url, price="164")["offers"]
        tip = ('<button class="price-tip" data-price-tooltip title="180 Kč, 41 Kč za kus">164 Kč</button>'
               '<span class="sr-only">Aktuální cena 164 Kč. Původní cena 180 Kč. Cena za kus 41 Kč.</span>')
        span_tip = ('<span class="price-tip" data-price-tooltip>164&nbsp;Kč</span>'
                    '<span class="sr-only">Cena balíčku 164 Kč Cena za kus 41 Kč Cena za ks 41 Kč</span>')
        for price_markup in (tip, span_tip):
            html = vilgain_page(
                offers=[single, pack], price=price_markup, selected="/synthetic/4x10001", sku="4x10001",
            )
            for preview in (False, True):
                with self.responses((200, {"Content-Type": "text/html"}, html)):
                    offer = fetch.fetch(url, fetch.VILGAIN_ADAPTER, preview=preview)["offer"]
                    self.assertEqual((offer["sku"], offer["price"], offer["availability"]),
                                     ("4x10001", "164.00", "in_stock"))
        for markup in (tip.replace(">164 Kč</button>", ">41 Kč</button>"),
                       span_tip.replace(">164&nbsp;Kč</span>", ">41&nbsp;Kč</span>"), tip + " jen pro členy",
                       tip + '<button class="price-tip" data-price-tooltip>164 Kč</button>'):
            html = vilgain_page(offers=[single, pack], price=markup, selected="/synthetic/4x10001", sku="4x10001")
            with self.responses((200, {"Content-Type": "text/html"}, html)):
                self.assertEqual(fetch.fetch(url, fetch.VILGAIN_ADAPTER)["reason"], "offer_unverified")

    def test_vilgain_original_price_belongs_to_the_selected_variant_and_never_blocks_its_price(self):
        base = '<div class="c-variant-picker-item__price c-variant-picker-item__price--base">%s</div>'
        current = '249,90 Kč</span>'
        for markup, expected in ((base % "1&nbsp;299 Kč", "1299.00"), ("", None), (base % "249,90 Kč", None),
                                 (base % "199 Kč", None), (base % "od 300 Kč", None),
                                 (base % "300 Kč" + base % "310 Kč", None)):
            html = vilgain_page().decode().replace(current, current + markup).encode()
            for preview in (False, True):
                with self.responses((200, {"Content-Type": "text/html"}, html)):
                    result = fetch.fetch(VILGAIN_VARIANT, fetch.VILGAIN_ADAPTER, preview=preview)
                self.assertEqual(result["offer"]["price"], "249.90")
                self.assertEqual(result.get("original_price"), expected)

    def test_shop_original_price_comes_from_the_box_of_the_verified_price(self):
        def shoptet(url, box):
            return shoptet_page(url).replace(b"</main>", box.encode() + b"</main>")

        def box(original, current="249,90 Kč"):
            return (f'<div class="p-final-price-wrapper"><span class="price-standard"><span>{original}</span></span>'
                    f'<strong class="price-final"><span class="price-final-holder">{current}</span></strong></div>')

        related = '<div class="product"><span class="price-standard">999 Kč</span></div>'
        cases = []
        for shop, adapter in (("www.momenti.cz", "momenti-microdata-v1"), ("www.ifantazie.cz", "ifantazie-microdata-v1")):
            url = f"https://{shop}/synthetic/"
            cases += [(url, adapter, shoptet(url, markup), expected) for markup, expected in (
                (box("1&nbsp;299 Kč") + related, "1299.00"), (related, None), (box("199 Kč"), None),
                (box("299 Kč", "199 Kč"), None), (box("od 299 Kč"), None), (box("299 Kč") * 2, None))]
        cases += [(FLAMARO_URL, fetch.FLAMARO_ADAPTER, flamaro_page(), "399.00"),
                  (FLAMARO_URL, fetch.FLAMARO_ADAPTER, flamaro_page().replace(b"<s>399", b"<s>199"), None)]
        for url, adapter, html, expected in cases:
            with self.subTest(url=url, expected=expected), self.responses((200, {"Content-Type": "text/html"}, html)):
                result = fetch.fetch(url, adapter)
                self.assertEqual(result["offer"]["price"], "249.90")
                self.assertEqual(result.get("original_price"), expected)

    def test_datart_sale_uses_the_displayed_price_and_keeps_the_original(self):
        url = "https://www.datart.cz/synthetic.html"
        strike = ('<span class="cut-price--strike"><span class="sr-only">Nejnižší cena za posledních 30 dní.</span>'
                  ' 1&nbsp;499 Kč</span>').encode()
        html = datart_page(url)
        self.assertEqual(html.count(b'"price": "1249.90"'), 1)
        sale = html.replace(b'"price": "1249.90"', b'"price": "1499.00", "salePrice": "1249.90"')
        marker = b'<div data-qa="actual-price">'
        for page_html, price, original in ((sale.replace(marker, strike + marker, 1), "1249.90", "1499.00"),
                                           (sale, "1249.90", None), (html, "1249.90", None),
                                           (html.replace(b'"price": "1249.90"', b'"price": "1249.90", "salePrice": "999"'), None, None)):
            with self.responses((200, {"Content-Type": "text/html"}, page_html)):
                result = fetch.fetch(url, fetch.DATART_ADAPTER)
            self.assertEqual(result.get("offer", {}).get("price"), price)
            self.assertEqual(result.get("original_price"), original)

    def test_alza_original_price_must_describe_the_current_day(self):
        url = "https://www.alza.cz/maxi/synthetic-d100000000.htm"
        today, earlier = (day.isoformat() + "T00:00:00.000Z" for day in
                          (datetime.now(UTC).date(), datetime.now(UTC).date() - timedelta(days=1)))
        for series, expected in (([{"x": earlier, "y": 299}, {"x": today, "y": 269}], "269.00"),
                                 ([{"x": earlier, "y": 269}, {"x": today, "y": None}], None),
                                 ([{"x": earlier, "y": 269}], None), ([{"x": today, "y": 202}], None),
                                 ([{"x": today, "y": "269"}], None), ([{"x": today, "y": -5}], None),
                                 ("269", None), (None, None)):
            body = {"metadata": {"itemId": "100000000", "name": "Synthetic product"},
                    "data": {"currentPrice": [{"x": today, "y": 202}], "originalPrice": series}}
            with self.responses(ALZA_REFUSED, (200, {"Content-Type": "application/json"}, json.dumps(body).encode())):
                result = fetch.fetch(url, alza_history.ADAPTER)
            self.assertEqual(result["offer"]["price"], "202.00")
            self.assertEqual(result.get("original_price"), expected)

    def alza_product(self, **changes):
        return {"data": {"id": 100000000, "name": "Synthetic  product", "price": "1\xa0349\xa0Kč",
                         "priceNoCurrency": 1349.34, "cprice": None, "avail": "Skladem > 5\xa0ks",
                         "img": "https://image.alza.cz/products/SYN-1/SYN-1.jpg?width=190&height=190",
                         "priceInfoV3": {"promoPrices": []}} | changes}

    def test_alza_offer_uses_the_member_price_stock_and_earlier_history(self):
        url = "https://www.alza.cz/maxi/synthetic-d100000000.htm"
        today = datetime.now(UTC).date()
        yesterday = (today - timedelta(days=1)).isoformat()
        history = {"metadata": {"itemId": "100000000", "name": "Synthetic product"},
                   "data": {"currentPrice": [{"x": yesterday + "T00:00:00.000Z", "y": 999}]}}

        def read(product, second=history):
            answers = [(200, {"Content-Type": "application/json; charset=utf-8"}, json.dumps(body).encode())
                       if isinstance(body, dict) else body for body in (product, second)]
            with self.responses(*answers) as (clients, connect):
                return fetch.fetch(url + "?utm_source=private-tracking", alza_history.ADAPTER), clients, connect

        def member(price, kind=4):
            return {"promoPrices": [{"priceType": kind, "primaryPrice": price}]}

        result, clients, connect = read(self.alza_product(priceInfoV3=member("1 214,-"), cprice="1\xa0499\xa0Kč"))
        self.assertEqual((result["offer"]["price"], result["offer"]["availability"], result["offer"]["name"]),
                         ("1214.00", "in_stock", "Synthetic product"))
        self.assertEqual(result["history"], [[yesterday, "999.00"], [today.isoformat(), "1214.00"]])
        self.assertEqual(result["original_price"], "1499.00")
        self.assertEqual(result["image_url"], "https://image.alza.cz/products/SYN-1/SYN-1.jpg")
        self.assertEqual([call.args[0] for call in connect.call_args_list], ["www.alza.cz", "api.hlidacshopu.cz"])
        self.assertEqual(clients[0].request.call_args.args[1],
                         "/Services/RestService.svc/v13/product/100000000?country=CZ")
        for details in (None, {}, member("1 214,-", kind=2), member("1 400,-"), member("od 1 214,-"), member(None),
                        {"promoPrices": "1214"}):
            with self.subTest(details=details):
                result, _, _ = read(self.alza_product(priceInfoV3=details))
                self.assertEqual(result["offer"]["price"], "1349.00")
                self.assertNotIn("original_price", result)
        for label, expected in (("Momentálně nedostupné ", "out_of_stock"), ("Skladem u dodavatele", "backorder"),
                                ("Na cestě 1\xa0ks", "backorder"),
                                ("Synthetic", "unknown"), (None, "unknown")):
            self.assertEqual(read(self.alza_product(avail=label))[0]["offer"]["availability"], expected)
        for unavailable in ((503, {}, b""), {"metadata": None}, {"metadata": {"itemId": "1", "name": "Other"}}):
            with self.subTest(history=unavailable):
                self.assertEqual(read(self.alza_product(), unavailable)[0]["history"], [[today.isoformat(), "1349.00"]])

    def test_alza_coupon_price_counts_only_with_its_code_and_when_it_is_the_lowest(self):
        def promotion(price, code=None, kind=3):
            return {"priceType": kind, "primaryPrice": price, "discountCouponCode": code}

        coupon, member = promotion("1 214,-", "SYNTHETIC10"), promotion("1 200,-", kind=4)
        for promotions, price, code in (
                ([coupon], "1214.00", "SYNTHETIC10"),
                ([coupon, promotion("1 100,-", "SYNTHETIC20")], "1100.00", "SYNTHETIC20"),
                ([coupon, member], "1200.00", None), ([member, promotion("1 150,-", "SYNTHETIC15")], "1150.00", "SYNTHETIC15"),
                ([promotion("1 200,-", "SYNTHETIC11"), member], "1200.00", None),
                ([promotion("1 400,-", "SYNTHETIC10")], "1349.00", None), ([promotion("od 1 214,-", "SYNTHETIC10")], "1349.00", None),
                *(([promotion("1 214,-", bad)], "1349.00", None) for bad in (None, "", "S", "S" * 41, "<b>KOD</b>", "DVE SLOVA", 10)),
                ([promotion("1 214,-", "SYNTHETIC10", kind=2)], "1349.00", None)):
            with self.subTest(promotions=promotions):
                product = self.alza_product(priceInfoV3={"promoPrices": promotions})
                with self.responses((200, {"Content-Type": "application/json"}, json.dumps(product).encode()), (503, {}, b"")):
                    result = fetch.fetch("https://www.alza.cz/maxi/synthetic-d100000000.htm", alza_history.ADAPTER)
                self.assertEqual((result["offer"]["price"], result.get("discount_code")), (price, code))
                self.assertEqual(result["history"][-1][1], price)

    def test_alza_refusal_or_mismatch_falls_back_to_a_price_from_today_only(self):
        url = "https://www.alza.cz/maxi/synthetic-d100000000.htm"
        today = datetime.now(UTC).date()
        headers = {"Content-Type": "application/json"}

        def history(day):
            return (200, headers, json.dumps({"metadata": {"itemId": "100000000", "name": "Synthetic product"},
                "data": {"currentPrice": [{"x": day.isoformat() + "T00:00:00.000Z", "y": 999}]}}).encode())

        unusable = [(200, headers, json.dumps(self.alza_product(**changes)).encode()) for changes in (
            {"id": 100000001}, {"id": "100000000"}, {"price": "od 999 Kč"}, {"price": None}, {"priceNoCurrency": 1500},
            {"name": " "})]
        for answer in (ALZA_REFUSED, (302, {"Location": "https://example.test/"}, b""), (200, headers, b"[]"),
                       (200, {"Content-Type": "text/html"}, b"<html>"), *unusable):
            with self.subTest(answer=answer):
                with self.responses(answer, history(today)):
                    result = fetch.fetch(url, alza_history.ADAPTER)
                self.assertEqual((result["offer"]["price"], result["offer"]["availability"]), ("999.00", "unknown"))
        with self.responses(ALZA_REFUSED, history(today - timedelta(days=1))):
            self.assertEqual(fetch.fetch(url, alza_history.ADAPTER)["reason"], "offer_unverified")
        with self.responses((429, {"Retry-After": "7200"}, b""), history(today)):
            result = fetch.fetch(url, alza_history.ADAPTER)
            self.assertEqual((result["status"], result["retry_after"]), ("ok", 7200))
        with self.responses((429, {"Retry-After": "7200"}, b""), (403, {}, b"")):
            result = fetch.fetch(url, alza_history.ADAPTER)
            self.assertEqual((result["status"], result["retry_after"]), ("blocked", 7200))

    def test_structured_variant_extraction_is_not_a_verified_discount(self):
        html = shoptet_page(URL.replace("two", "one")).replace(b"249.90", b"1.00") + shoptet_page(URL)
        with self.responses((200, {"Content-Type": "text/html; charset=utf-8"}, html)) as (clients, _), \
                patch.dict(os.environ, {"HTTPS_PROXY": "http://127.0.0.1:1234", "HTTP_PROXY": "synthetic"}):
            result = fetch.fetch(URL, ADAPTER)
            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["offer"]["price"], "249.90")
            self.assertEqual(result["offer"]["conditions_verification"], "not_verified")
            headers = clients[0].request.call_args.kwargs["headers"]
            self.assertNotIn("Cookie", headers)
            self.assertEqual(headers["Accept-Encoding"], "identity")
            clients[0].close.assert_called_once()

    def test_redirect_rechecks_identity_and_refuses_other_hosts_private_ips_and_variants(self):
        for target in ("http://www.momenti.cz/synthetic/?variant=two", "https://127.0.0.1/",
                       "https://other.example/synthetic/?variant=two", "?variant=one",
                       "https://user:secret@www.momenti.cz/synthetic/?variant=two", "/other"):
            with self.subTest(target=target), self.responses((302, {"Location": target}, b"")) as (_, connect):
                self.assertEqual(fetch.fetch(URL, ADAPTER)["status"], "failed")
                self.assertEqual(connect.call_count, 1)
        body = shoptet_page(URL)
        with self.responses((301, {"Location": URL + "&utm_source=synthetic"}, b""),
                            (200, {"Content-Type": "text/html"}, body)) as (_, connect):
            self.assertEqual(fetch.fetch(URL, ADAPTER)["status"], "ok")
            self.assertEqual(connect.call_count, 2)

    def test_rebinding_between_redirects_is_rejected_before_connect(self):
        url = URL
        public = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("8.8.8.8", 443))
        private = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", 443))
        client = Mock()
        response = client.getresponse.return_value
        response.status = 301
        response.getheader.side_effect = lambda key, default=None: {"Location": url + "&utm_source=x"}.get(key, default)
        raw = Mock()
        raw.getpeername.return_value = public[-1]
        with patch.object(socket, "getaddrinfo", side_effect=[[public], [private]]) as resolver, \
                patch.object(socket, "socket", return_value=raw), \
                patch.object(fetch.ssl, "create_default_context"), \
                patch.object(fetch.http.client, "HTTPSConnection", return_value=client):
            self.assertEqual(fetch.fetch(url, "momenti-microdata-v1")["reason"], "destination_denied")
            self.assertEqual(resolver.call_count, 2)
            raw.connect.assert_called_once_with(public[-1])

    def test_blocked_rate_limited_and_error_pages_are_not_parsed_or_retried(self):
        for status in (401, 403, 429, 500):
            with self.subTest(status=status), self.responses((status, {"Retry-After": "172800"}, b"PRIVATE_PAGE")) as (clients, connect):
                result = fetch.fetch(URL, ADAPTER)
                self.assertEqual(result["status"], "blocked" if status != 500 else "failed")
                self.assertEqual(result["retry_after"], 172800)
                self.assertNotIn("offer", result)
                self.assertEqual(connect.call_count, 1)
                clients[0].getresponse.return_value.read.assert_not_called()

    def test_response_size_encoding_content_type_and_product_conditions_fail_closed(self):
        for headers, body in (({"Content-Type": "text/html", "Content-Length": str(fetch.MAX_BYTES + 1)}, b""),
                              ({"Content-Type": "text/html", "Content-Length": "1000"}, b"short"),
                              ({"Content-Type": "text/html", "Content-Encoding": "gzip"}, b""),
                              ({"Content-Type": "application/json"}, b"{}"),
                              ({"Content-Type": "text/html"}, b"x" * (fetch.MAX_BYTES + 1)),
                              ({"Content-Type": "text/html"}, conditional_page("validForMemberTier")),
                              ({"Content-Type": "text/html"}, conditional_page("eligibleQuantity"))):
            with self.subTest(headers=headers), self.responses((200, headers, body)):
                self.assertEqual(fetch.fetch(URL, ADAPTER)["status"], "failed")

    def test_unknown_shops_never_make_a_network_request(self):
        with patch.object(fetch, "connection", side_effect=AssertionError("network forbidden")):
            self.assertEqual(fetch.fetch("https://shop.example/item", "unsupported")["status"], "unsupported")
            self.assertEqual(fetch.fetch("https://other.example/item", ADAPTER)["status"], "failed")

    def test_ifantazie_uses_scoped_microdata_not_banner_or_shipping_prices(self):
        url = "https://www.ifantazie.cz/synthetic-shop-item/"
        with self.responses((200, {"Content-Type": "text/html"}, shoptet_page(url))):
            result = fetch.fetch(url, "ifantazie-microdata-v1")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["offer"]["price"], "249.90")
        self.assertEqual(result["offer"]["sku"], "SYNTHETIC-SHOP-1")
        self.assertEqual(result["offer"]["conditions_verification"], "not_verified")
        self.assertEqual(result["image_url"],
                         "https://cdn.myshoptet.com/usr/www.ifantazie.cz/user/shop/big/synthetic.jpg")
        for path in ("other.example/user/shop/big/synthetic.jpg",
                     "www.ifantazie.cz/user/shop/big/%2e%2e%2fsynthetic.jpg"):
            other = shoptet_page(url).replace(
                b"www.ifantazie.cz/user/shop/big/synthetic.jpg", path.encode())
            with self.subTest(path=path), self.responses((200, {"Content-Type": "text/html"}, other)):
                self.assertNotIn("image_url", fetch.fetch(url, "ifantazie-microdata-v1"))
        with self.responses((200, {"Content-Type": "text/html"}, page(product(url=url)).encode())):
            self.assertEqual(fetch.fetch(url, "ifantazie-microdata-v1")["reason"], "offer_unverified")

    def test_ifantazie_falls_back_to_the_main_named_availability_label(self):
        url = "https://www.ifantazie.cz/synthetic-shop-item/"
        markup = b'<link itemprop="availability" href="https://schema.org/InStock">'
        label = ('<div class="availability-value"><span class="availability-label" '
                 'data-testid="labelAvailability">k dodání do 4 týdnů</span></div>').encode()
        html = shoptet_page(url).replace(markup, b"").replace(b"</main>", label + b"</main>")
        with self.responses((200, {"Content-Type": "text/html"}, html)):
            result = fetch.fetch(url, "ifantazie-microdata-v1")
            self.assertEqual(result["offer"]["availability"], "backorder")
            self.assertEqual(result["offer"]["price"], "249.90")
        for invalid in (html.replace(label + b"</main>", b"</main>" + label), html.replace(label, label * 2)):
            with self.responses((200, {"Content-Type": "text/html"}, invalid)):
                self.assertEqual(fetch.fetch(url, "ifantazie-microdata-v1")["reason"], "offer_unverified")

    def test_datart_preview_and_collection_verify_exact_variant_price_stock_and_photo(self):
        url = "https://www.datart.cz/synthetic-black.html"
        for preview, stock, label, expected in ((True, "InStoreOnly", "state-onlyPickup", "limited"),
                                                 (False, "InStock", "state-inStock", "in_stock"),
                                                 (False, "BackOrder", "state-atSupplier", "backorder")):
            body = datart_page(url, availability=stock, stock_class=label)
            with self.responses((200, {"Content-Type": "text/html"}, body)):
                outcome = fetch.fetch(url + "?utm_source=synthetic", fetch.DATART_ADAPTER, preview=preview, identify=True)
            self.assertEqual(outcome["status"], "ok", outcome)
            self.assertEqual(outcome["offer"]["price"], "1249.90")
            self.assertEqual(outcome["offer"]["availability"], expected)
            self.assertEqual(outcome["gtin"], "0000000000017")
            self.assertEqual(outcome["image_url"], "https://image.datart.cz/foto/500/1/2/3/product_123.jpg")

    def test_datart_link_without_suffix_current_photo_size_and_escaped_name(self):
        url = "https://www.datart.cz/synthetic-black"
        body = (datart_page(url).replace(b"/foto/500/", b"/foto/600/")
                .replace(b'"name": "Synthetic product"', b'"name": "Synthetic&#x27;s product"'))
        with self.responses((200, {"Content-Type": "text/html"}, body)):
            outcome = fetch.fetch(url, fetch.DATART_ADAPTER, identify=True)
        self.assertEqual(outcome["status"], "ok", outcome)
        self.assertEqual(outcome["offer"]["name"], "Synthetic's product")
        self.assertEqual(outcome["image_url"], "https://image.datart.cz/foto/600/1/2/3/product_123.jpg")
        # The two link forms are never assumed to be the same product.
        with self.responses((200, {"Content-Type": "text/html"}, body)):
            self.assertEqual(fetch.fetch(url + ".html", fetch.DATART_ADAPTER)["reason"], "offer_unverified")

    def test_datart_zero_price_counts_as_sold_out_only_when_the_shop_says_so(self):
        url = "https://www.datart.cz/synthetic-black"
        zero = datart_page(url, display="0&nbsp;Kč", availability="OutOfStock", stock_class="state-soldOut").replace(
            b'"price": "1249.90"', b'"price": 0')
        for body, reason in ((zero, "source_out_of_stock"), (zero.replace(b"OutOfStock", b"InStock"), "offer_unverified"),
                             (zero.replace("0&nbsp;Kč".encode(), "990 Kč".encode()), "offer_unverified")):
            with self.responses((200, {"Content-Type": "text/html"}, body)):
                self.assertEqual(fetch.fetch(url, fetch.DATART_ADAPTER)["reason"], reason)

    def test_flamaro_preview_and_collection_verify_the_exact_public_offer(self):
        body = flamaro_page()
        for preview in (True, False):
            with self.responses((200, {"Content-Type": "text/html"}, body)):
                outcome = fetch.fetch(FLAMARO_URL + "?utm_source=synthetic", fetch.FLAMARO_ADAPTER,
                                      preview=preview, identify=True)
            self.assertEqual(outcome["status"], "ok", outcome)
            self.assertEqual(outcome["offer"]["sku"], "SYNTHETIC-2")
            self.assertEqual(outcome["offer"]["price"], "249.90")
            self.assertEqual(outcome["offer"]["availability"], "in_stock")
            self.assertEqual(outcome["image_url"],
                             "https://www.flamaro.cz/files/products_images/large/s/synthetic%2C_black.jpg")
            self.assertNotIn("gtin", outcome)
            self.assertNotIn("variant_url", outcome)

    def test_flamaro_rejects_unverified_variant_price_or_stock(self):
        invalid = (flamaro_page(FLAMARO_URL.replace("black", "white")), flamaro_page(sku="OTHER"),
                   flamaro_page(display="199 Kč"), flamaro_page(display=None), flamaro_page(priceCurrency="EUR"),
                   flamaro_page(validForMemberTier="Club"), flamaro_page(eligibleQuantity={"minValue": 2}),
                   flamaro_page(stock=""), flamaro_page(stock="na dotaz"),
                   flamaro_page() + page(product()).encode(),
                   flamaro_page().replace(b'<div class="prices">', b'<div class="prices" hidden>'))
        for html in invalid:
            with self.responses((200, {"Content-Type": "text/html"}, html)):
                self.assertEqual(fetch.fetch(FLAMARO_URL, fetch.FLAMARO_ADAPTER)["reason"], "offer_unverified")
        for status in (403, 429, 503):
            with self.responses((status, {"Retry-After": "90"}, b"")):
                result = fetch.fetch(FLAMARO_URL, fetch.FLAMARO_ADAPTER)
                self.assertEqual(result["retry_after"], 90)
        with patch.object(fetch, "connection") as connect:
            for url in (FLAMARO_URL + "?variant=another", "https://www.flamaro.cz/grily/"):
                self.assertEqual(fetch.fetch(url, fetch.FLAMARO_ADAPTER)["reason"], "destination_denied")
            connect.assert_not_called()

    def test_flamaro_binds_weber_gtin_to_exact_article_even_with_raw_newlines_in_reviews(self):
        body = flamaro_page(sku="12345", manufacturer_fields={"brand": "Weber", "manufacturer": "Weber",
                                                              "model": "12345", "productID": "12345",
                                                              "review": {"reviewBody": "example\nreview"}})
        body = body.replace(b"example\\nreview", b"example\nreview")
        target = "https://www.weber.com/CZ/cs/gril/12345.html"
        detail = (f'<link rel="canonical" href="{target}">'
                  '<div class="product-detail product-wrapper" data-pid="12345" data-upc="000000000017"></div>').encode()
        published = (200, {"Content-Type": "text/html"}, body)
        redirect = (301, {"Location": target}, b"")
        with self.responses(published, redirect, (200, {"Content-Type": "text/html"}, detail)) as (clients, connect):
            result = fetch.fetch(FLAMARO_URL, fetch.FLAMARO_ADAPTER, preview=True, identify=True)
            self.assertEqual(result["gtin"], "000000000017")
            self.assertEqual(result["offer"]["sku"], "12345")
            self.assertNotIn("weber_article", result["offer"])
            self.assertEqual([call.args[0] for call in connect.call_args_list],
                             ["www.flamaro.cz", "www.weber.com", "www.weber.com"])
            self.assertEqual([client.request.call_args.args[1] for client in clients[1:]],
                             ["/CZ/cs/12345.html", "/CZ/cs/gril/12345.html"])
        for location in (target.replace("12345", "12346"), target.replace("www.weber.com", "other.example"),
                         target.replace("/gril/", "/%2e%2e/"), target.replace("/cs/", "/sk/")):
            with self.responses(published, (301, {"Location": location}, b"")) as (_, connect):
                result = fetch.fetch(FLAMARO_URL, fetch.FLAMARO_ADAPTER, identify=True)
                self.assertEqual(result["status"], "ok", result)
                self.assertNotIn("gtin", result)
                self.assertEqual(connect.call_count, 2)
        for invalid in (detail.replace(b'data-pid="12345"', b'data-pid="12346"'),
                        detail.replace(b'000000000017', b'000000000018'), detail + detail):
            with self.responses(published, redirect, (200, {"Content-Type": "text/html"}, invalid)):
                self.assertNotIn("gtin", fetch.fetch(FLAMARO_URL, fetch.FLAMARO_ADAPTER, identify=True))
        with self.responses(published, (429, {"Retry-After": "100"}, b"")):
            result = fetch.fetch(FLAMARO_URL, fetch.FLAMARO_ADAPTER, identify=True)
            self.assertEqual(result["offer"]["price"], "249.90")
            self.assertEqual(result["retry_after"], 86400)
            self.assertNotIn("gtin", result)

    def test_flamaro_preserves_price_for_unavailable_items_and_ignores_unverified_photos(self):
        for display in ("249,90 Kč", None):
            with self.responses((200, {"Content-Type": "text/html"},
                                 flamaro_page(display=display, stock="na dotaz", availability=None))):
                result = fetch.fetch(FLAMARO_URL, fetch.FLAMARO_ADAPTER)
            self.assertEqual(result["reason"], "source_out_of_stock")
            self.assertEqual(result["offer"]["availability"], "out_of_stock")
            self.assertIsNone(result["offer"]["price"])
        for src in (b"/files/products_images/large/s/another.jpg", b"https://other.example/black.jpg",
                    b"/files/products_images/large/s/%2e%2e%2fother.jpg", b"https://[invalid"):
            body = flamaro_page().replace(b"/files/products_images/large/s/synthetic%2C_black.jpg", src)
            with self.responses((200, {"Content-Type": "text/html"}, body)):
                result = fetch.fetch(FLAMARO_URL, fetch.FLAMARO_ADAPTER)
            self.assertEqual(result["status"], "ok", result)
            self.assertNotIn("image_url", result)

    def test_datart_rejects_mismatched_and_conditional_offers_and_allows_explicit_unpriced_stock(self):
        url = "https://www.datart.cz/synthetic-black.html"
        body = datart_page(url)
        invalid = (datart_page(url, display="999 Kč"), datart_page(url, validForMemberTier="Club"),
                   datart_page(url, priceCurrency="EUR"), datart_page(url, display=None),
                   datart_page(url, stock_class="state-onlyPickup"), datart_page(url.replace("black", "white")),
                   body.replace(b'data-match="SYNTHETIC-1"', b'data-match="SYNTHETIC-2"'))
        for html in invalid:
            with self.responses((200, {"Content-Type": "text/html"}, html)):
                self.assertEqual(fetch.fetch(url, fetch.DATART_ADAPTER)["reason"], "offer_unverified")
        ambiguous_metadata = body.replace(b'data-ean="0000000000017"', b'data-ean="0000000000024"').replace(
            b'/500/1/2/3/product_123.jpg', b'/500/1/2/3/product_456.jpg')
        with self.responses((200, {"Content-Type": "text/html"}, ambiguous_metadata)):
            outcome = fetch.fetch(url, fetch.DATART_ADAPTER, identify=True)
        self.assertEqual(outcome["status"], "ok")
        self.assertNotIn("gtin", outcome)
        self.assertNotIn("image_url", outcome)
        sold_out = datart_page(url, display=None, availability="OutOfStock", stock_class="")
        with self.responses((200, {"Content-Type": "text/html"}, sold_out)):
            outcome = fetch.fetch(url, fetch.DATART_ADAPTER)
        self.assertEqual(outcome["reason"], "source_out_of_stock")
        self.assertIsNone(outcome["offer"]["price"])
        with self.responses((429, {"Retry-After": "90"}, b"")):
            self.assertEqual(fetch.fetch(url, fetch.DATART_ADAPTER)["retry_after"], 90)
        for suffix in ("?variant=other", "?do=addToBasket"):
            self.assertEqual(fetch.fetch(url + suffix, fetch.DATART_ADAPTER)["reason"], "destination_denied")

    def test_kulina_direct_preview_and_collection_use_visible_price_and_exact_variant(self):
        url = "https://www.kulina.cz/synthetic-pan-24-cm/"
        html = kulina_page(url)
        for preview in (True, False):
            with self.subTest(preview=preview), self.responses((200, {"Content-Type": "text/html"}, html)) as (clients, connect):
                result = fetch.fetch(url, fetch.KULINA_ADAPTER, preview=preview, identify=True)
                self.assertEqual(result["status"], "ok")
                offer = result["offer"]
                self.assertEqual((offer["sku"], offer["price"], offer["currency"], offer["availability"], result["gtin"]),
                                 ("SYNTHETIC-SHOP-1", "249.90", "CZK", "in_stock", "0000000000017"))
                self.assertEqual(clients[0].request.call_args.args[1], "/synthetic-pan-24-cm/")
                self.assertEqual(connect.call_count, 1)

    def test_kulina_unverified_page_uses_only_an_exact_feed_offer(self):
        url = "https://www.kulina.cz/synthetic-pan-24-cm/"
        other = url.replace("24-cm", "28-cm")
        for html in (kulina_page(url, visible_price="199,00 Kč"), kulina_page(other)):
            with self.subTest(html=html), self.responses(
                    (200, {"Content-Type": "text/html"}, html),
                    (200, {"Content-Type": "text/xml"}, kulina_feed(kulina_item(other), kulina_item(url))),
            ) as (clients, _):
                result = fetch.fetch(url, fetch.KULINA_ADAPTER, identify=True)
                self.assertEqual((result["offer"]["price"], result["offer"]["sku"]), ("1249.90", "SYNTHETIC-24"))
                self.assertEqual(clients[1].request.call_args.args[1], "/heureka/export/products.xml")

    def test_kulina_retry_after_on_html_does_not_read_page_or_feed(self):
        url = "https://www.kulina.cz/synthetic-pan-24-cm/"
        for status in (200, 302, 403, 429):
            with self.subTest(status=status), self.responses((status, {"Retry-After": "90"}, b"")) as (clients, connect):
                self.assertEqual(fetch.fetch(url, fetch.KULINA_ADAPTER)["retry_after"], 90)
                clients[0].getresponse.return_value.read.assert_not_called()
                self.assertEqual(connect.call_count, 1)

    def test_kulina_feed_fallback_uses_the_requested_variant_and_public_price(self):
        base = "https://www.kulina.cz/synthetic-pan-"
        small, large = f"{base}24-cm/", f"{base}28-cm/"
        xml = kulina_feed(kulina_item(small), kulina_item(large, sku="SYNTHETIC-28", price="1599,00", delivery="4"))
        headers = {"Content-Type": "text/xml", "Content-Encoding": "gzip"}
        for url, sku, price, stock in ((small, "SYNTHETIC-24", "1249.90", "in_stock"),
                                        (large, "SYNTHETIC-28", "1599.00", "backorder")):
            for preview in (True, False):
                with self.subTest(sku=sku, preview=preview), self.responses(
                        (403, {}, b""), (200, headers, gzip.compress(xml)),
                ) as (clients, _):
                    result = fetch.fetch(url + "?utm_source=synthetic", fetch.KULINA_ADAPTER, preview=preview)
                    self.assertEqual(result["status"], "ok")
                    offer = result["offer"]
                    self.assertEqual((offer["sku"], offer["price"], offer["currency"], offer["availability"]),
                                     (sku, price, "CZK", stock))
                    self.assertNotIn("variant_url", result)
                    self.assertEqual(clients[1].request.call_args.args[1], "/heureka/export/products.xml")

    def test_kulina_rejects_nonexact_ambiguous_or_conditional_offers(self):
        url = "https://www.kulina.cz/synthetic-pan-24-cm/"
        item = kulina_item(url)
        for invalid in (kulina_feed(kulina_item(url.replace("24-cm", "28-cm"))), kulina_feed(item, item),
                        kulina_feed(kulina_item(url, sku="")), kulina_feed(kulina_item(url, price="")),
                        kulina_feed(kulina_item(url, delivery="")), kulina_feed(kulina_item(url, price="12 EUR")),
                        kulina_feed(kulina_item(url, extra="<SALES_VOUCHER><CODE>CLUB</CODE></SALES_VOUCHER>")),
                        kulina_feed(kulina_item(url, extra="<ITEM_TYPE>bazar</ITEM_TYPE>"))):
            with self.subTest(feed=invalid), self.responses((403, {}, b""), (200, {"Content-Type": "text/xml"}, invalid)):
                self.assertEqual(fetch.fetch(url, fetch.KULINA_ADAPTER)["reason"], "offer_unverified")
        with patch.object(fetch, "connection", side_effect=AssertionError("ambiguous URL must not fetch")):
            self.assertEqual(fetch.fetch(url + "?variant=other", fetch.KULINA_ADAPTER)["reason"], "offer_unverified")

    def test_kulina_catalog_links_and_rechecks_the_exact_gtin(self):
        from scripts.wishlist_discovery import catalog

        url = "https://www.kulina.cz/synthetic-pan-24-cm/"
        other = "https://www.kulina.cz/synthetic-pan-28-cm/"
        barcode = "0000000000017"
        xml = kulina_feed(kulina_item(url), kulina_item(other, ean="0000000000024"))
        header = {"Content-Type": "text/xml"}
        with self.responses((200, header, xml)):
            self.assertEqual(catalog("www.kulina.cz", "0" + barcode)["urls"], [url])
        with self.responses((403, {}, b""), (200, header, xml)):
            self.assertEqual(fetch.fetch(url, fetch.KULINA_ADAPTER, identify=True)["gtin"], barcode)
        with self.responses((200, header, kulina_feed(kulina_item(url), kulina_item(other)))):
            self.assertIsNone(catalog("www.kulina.cz", barcode)["urls"])
        with self.responses((429, {"Retry-After": "90"}, b"")):
            self.assertEqual(catalog("www.kulina.cz", barcode), {"http_status": 429, "retry_after": 90, "urls": None})

    def test_kulina_bounds_xml_and_rejects_dtd_invalid_gzip_and_truncation(self):
        url = "https://www.kulina.cz/synthetic-pan-24-cm/"
        item = kulina_feed(kulina_item(url))
        headers = {"Content-Type": "text/xml"}
        for response, encoding in ((b'<!DOCTYPE SHOP SYSTEM "https://other.example/">' + item, "identity"),
                                   (item[:-7], "identity"), (gzip.compress(item)[:-4], "gzip")):
            with self.subTest(encoding=encoding), self.responses(
                    (403, {}, b""), (200, headers | {"Content-Encoding": encoding}, response),
            ):
                self.assertEqual(fetch.fetch(url, fetch.KULINA_ADAPTER)["reason"], "invalid_document")
        with patch("scripts.wishlist_kulina.MAX_XML_BYTES", len(item) - 1), self.responses((403, {}, b""), (200, headers, item)):
            self.assertEqual(fetch.fetch(url, fetch.KULINA_ADAPTER)["reason"], "document_limit")

    def test_alza_accepts_only_explicit_new_condition_and_exact_product(self):
        url = "https://www.alza.cz/synthetic-product-d100000000.htm"
        record = product(url=url, itemCondition="https://schema.org/NewCondition")
        other = product(url="https://www.alza.cz/other-product-d100000001.htm", price="1.00")
        with self.responses((200, {"Content-Type": "text/html"}, alza_page([other, record]))):
            result = fetch.fetch(url, "alza-public-price-v1")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["offer"]["price"], "249.90")
        for condition in (None, "https://schema.org/UsedCondition", "https://schema.org/RefurbishedCondition"):
            offer = product(url=url, **({"itemCondition": condition} if condition else {}))
            with self.subTest(condition=condition), self.responses((200, {"Content-Type": "text/html"}, alza_page(offer))):
                self.assertEqual(fetch.fetch(url, "alza-public-price-v1")["reason"], "offer_unverified")

    def test_alza_refuses_member_prices_ambiguous_offers_and_wrong_query_identity(self):
        url = "https://www.alza.cz/synthetic-product-d100000000.htm"
        public = product(url=url, itemCondition="https://schema.org/NewCondition")
        member = product(url=url, price="199.00", itemCondition="https://schema.org/NewCondition", validForMemberTier="club")
        for records, requested in (([public, member], url), ([public, product(url=url, price="200.00", itemCondition="NewCondition")], url),
                                   ([public], url + "?variant=other")):
            with self.subTest(requested=requested), self.responses((200, {"Content-Type": "text/html"}, alza_page(records))):
                self.assertEqual(fetch.fetch(requested, "alza-public-price-v1")["reason"], "offer_unverified")
        with self.responses((200, {"Content-Type": "text/html"}, shoptet_page(url))):
            self.assertEqual(fetch.fetch(url, "alza-public-price-v1")["reason"], "offer_unverified")

    def test_new_adapters_keep_blocking_and_network_boundaries(self):
        for host, adapter in (("www.ifantazie.cz", "ifantazie-microdata-v1"), ("www.alza.cz", "alza-public-price-v1"),
                              ("www.kulina.cz", fetch.KULINA_ADAPTER)):
            url = "https://" + host + "/synthetic-product"
            for code in (403, 429):
                with self.subTest(host=host, code=code), self.responses((code, {"Retry-After": "86400"}, b"challenge")) as (clients, _):
                    result = fetch.fetch(url, adapter)
                    self.assertEqual(result["status"], "blocked")
                    self.assertEqual(result["http_status"], code)
                    self.assertNotIn("offer", result)
                    clients[0].getresponse.return_value.read.assert_not_called()
            with self.responses((302, {"Location": "https://127.0.0.1/"}, b"")) as (_, connect):
                self.assertEqual(fetch.fetch(url, adapter)["status"], "failed")
                self.assertEqual(connect.call_count, 1)
            with patch.object(fetch, "connection", side_effect=AssertionError("wrong host")):
                self.assertEqual(fetch.fetch("https://other.example/synthetic-product", adapter)["status"], "failed")

    def test_retry_after_accepts_http_dates_and_rejects_invalid_values(self):
        now = datetime(2026, 11, 11, 12, tzinfo=UTC)
        self.assertEqual(fetch.retry_delay("Thu, 12 Nov 2026 12:00:00 GMT", now), 86401)
        for value in (None, "-1", "not-a-date", "x" * 101):
            self.assertEqual(fetch.retry_delay(value, now), 0)

    def test_real_http_parser_preserves_read_bound(self):
        class BufferedSocket:
            def makefile(self, *args):
                return io.BytesIO(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n" + b"x" * 100)
        response = fetch.http.client.HTTPResponse(BufferedSocket())
        response.begin()
        self.assertEqual(len(response.read(17)), 17)


class WorkerTests(unittest.IsolatedAsyncioTestCase):
    def admission(self):
        return {"url": URL, "job": {"job_id": "a" * 32, "attempt_id": "b" * 32,
                "offer_id": "wo_synthetic", "generation": 1, "entry_version": 1,
                "url_sha256": hashlib.sha256(URL.encode()).hexdigest(), "adapter": "unsupported"}}

    async def test_real_subprocess_is_model_free_and_does_not_inherit_proxy_or_auth(self):
        result = await run_fetch(self.admission())
        self.assertEqual(result["status"], "unsupported")

    async def test_timeout_and_cancellation_reap_the_process(self):
        create = asyncio.create_subprocess_exec
        processes = []
        async def sleeper(*args, **kwargs):
            process = await create(sys.executable, "-c", "import time; time.sleep(60)", **kwargs)
            processes.append(process)
            return process
        with patch("scripts.wishlist_collector.asyncio.create_subprocess_exec", side_effect=sleeper):
            result = await run_fetch(self.admission(), timeout=0.05)
            self.assertEqual(result["reason"], "fetch_timeout")
            self.assertIsNotNone(processes[-1].returncode)
            task = asyncio.create_task(run_fetch(self.admission()))
            while len(processes) < 2:
                await asyncio.sleep(0.005)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertIsNotNone(processes[-1].returncode)


if __name__ == "__main__":
    unittest.main()
