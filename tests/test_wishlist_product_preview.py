"""Preview reuses collection without obtaining any write authority."""

import asyncio
from base64 import b64decode
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock
from unittest.mock import Mock, patch
from types import SimpleNamespace

from scripts.wishlist_discovery import links
from scripts.wishlist_interpreter import CategoryServer
from scripts.wishlist_media import IMAGE_FRAME_LIMIT, image_content
from scripts.wishlist_model import category_login, suggest_category, suggest_discovery
from scripts.wishlist_product_preview import PreviewServer
from scripts.wishlist_web_gateway import exchange


PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGOo7CsEAAL8AXl6GkipAAAAAElFTkSuQmCC"

def request(url):
    return {"protocol_version": 1, "operation": "web.preview", "request_id": "1" * 32,
            "arguments": {"url": url}}


class PreviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_vilgain_browser_only_follows_202_without_retry_after(self):
        url = "https://vilgain.cz/synthetic"
        browser = {"socket": "/tmp/not-used-browser.sock", "service_uid": 2001}
        fallback = {"status": "ok", "reason": "structured_offer_candidate", "http_status": 200, "retry_after": 0,
                    "offer": {"name": "Synthetic", "sku": "10001", "price": "12.00", "currency": "CZK",
                              "availability": "in_stock", "conditions_verification": "not_verified"},
                    "variant_url": url + "/small-10001"}
        for status, delay, expected in ((202, 0, "ready"), (202, 10, "retry_later"), (403, 0, "unavailable")):
            direct = AsyncMock(return_value={"status": "failed", "http_status": status, "retry_after": delay})
            server = PreviewServer("/tmp/not-used.sock", ingress_uid=1000, fetcher=direct, vilgain_browser=browser)
            with patch("scripts.wishlist_product_preview.socket_request", new_callable=AsyncMock) as fetch_browser:
                fetch_browser.return_value = fallback
                result = await server.respond(request(url))
            self.assertEqual(result["data"]["status"], expected)
            if expected == "ready":
                fetch_browser.assert_awaited_once_with(browser, {"protocol_version": 1, "operation": "browser.preview",
                                                                "url": url}, timeout=27)
                self.assertEqual(result["data"]["variant_url"], fallback["variant_url"])
                self.assertFalse(result["committed"])
            else:
                fetch_browser.assert_not_awaited()

    async def test_an_unlisted_shop_is_recognized_by_one_shopify_answer_or_reported_as_unsupported(self):
        url = "https://shop.example.com/products/synthetic"
        ready = {"status": "ok", "reason": "structured_offer_candidate", "http_status": 200, "retry_after": 0,
                 "offer": {"name": "Synthetic", "sku": "1", "price": "12.00", "currency": "CZK",
                           "availability": "in_stock", "conditions_verification": "not_verified"},
                 "variant_url": url + "?variant=1001"}
        throttled = {"status": "blocked", "http_status": 429, "retry_after": 0}
        now = [100]
        for refusal in ({"status": "failed", "http_status": 404, "retry_after": 0},
                        {"status": "failed", "http_status": 200, "retry_after": 0},
                        {"status": "failed", "http_status": None, "retry_after": 0}, throttled):
            fetcher = AsyncMock(return_value=refusal)
            server = PreviewServer("/tmp/not-used.sock", ingress_uid=1000, fetcher=fetcher, clock=lambda: now[0])
            for _ in range(2):
                self.assertEqual((await server.respond(request(url)))["data"], {"status": "unsupported"})
                now[0] += 3
            fetcher.assert_awaited_with({"url": url, "adapter": "shopify-storefront-v1"}, timeout=8, preview=True)
            self.assertEqual(fetcher.await_count, 1 if refusal is throttled else 2)
        fetcher = AsyncMock(side_effect=[ready, throttled])
        server = PreviewServer("/tmp/not-used.sock", ingress_uid=1000, fetcher=fetcher, clock=lambda: now[0])
        data = (await server.respond(request(url)))["data"]
        self.assertEqual((data["status"], data["variant_url"]), ("ready", ready["variant_url"]))
        saved = server.preview_result({"token": data["result_token"], "url": data["variant_url"]})
        self.assertEqual(saved["adapter"], "shopify-storefront-v1")
        # A recognized shop keeps the usual messages.
        for _ in range(2):
            now[0] += 3
            self.assertEqual((await server.respond(request(url)))["data"]["status"], "retry_later")
        fetcher = AsyncMock()
        server = PreviewServer("/tmp/not-used.sock", ingress_uid=1000, fetcher=fetcher)
        for other in ("https://shop.example.com/synthetic", "https://momenti.cz/products/synthetic",
                      "https://www.alza.cz/products/synthetic", url + "?checkout=true"):
            self.assertEqual((await server.respond(request(other)))["data"]["status"], "unsupported")
        fetcher.assert_not_awaited()

    async def test_the_other_name_of_a_supported_shop_keeps_one_shop(self):
        for name, host in (("fabini.cz", "www.fabini.cz"), ("www.roborock.cz", "roborock.cz")):
            for suffix in ("", "?variant=1001"):
                outcome = {"status": "ok", "http_status": 200, "retry_after": 0, "offer": {
                    "name": "Synthetic", "price": "12.00", "currency": "CZK", "availability": "in_stock"}}
                exact = f"https://{host}/products/synthetic?variant=1001"
                if not suffix:
                    outcome["variant_url"] = exact
                fetcher = AsyncMock(return_value=outcome)
                server = PreviewServer("/tmp/not-used.sock", ingress_uid=1000, fetcher=fetcher)
                data = (await server.respond(request(f"https://{name}/products/synthetic{suffix}")))["data"]
                self.assertEqual((data["status"], data["variant_url"]), ("ready", exact))
                fetcher.assert_awaited_once_with({"url": f"https://{host}/products/synthetic{suffix}",
                                                  "adapter": "shopify-storefront-v1"}, timeout=8, preview=True, identify=True)

    def test_public_catalog_links_allow_only_reviewed_product_urls(self):
        html = b'<a href="/non-product/">Link</a><a class="name" data-micro="url" href="/synthetic/">Product</a>'
        self.assertEqual(links("www.ifantazie.cz", html), ["https://www.ifantazie.cz/synthetic/"])

    def test_potten_pannen_catalog_uses_only_product_links_for_the_requested_search(self):
        shop = "www.pottenpannen.cz"
        model = {"searchTerm": "0000000000017", "products": [
            {"productUrl": "/p/synthetic-black?recommId=abc"},
            {"productUrl": "https://other.example/p/synthetic-black"},
            {"productUrl": "/p/synthetic-black?variant=brown"},
            {"productUrl": "/kategorie/synthetic"},
        ]}
        body = ("<script>const productListModel = " + json.dumps(model) + "</script>").encode()
        self.assertEqual(links(shop, body, model["searchTerm"]), ["https://www.pottenpannen.cz/p/synthetic-black"])
        with self.assertRaises(ValueError):
            links(shop, body, "0000000000024")

    def test_datart_catalog_uses_only_product_tiles_for_the_requested_search(self):
        shop = "www.datart.cz"
        barcode = "0000000000017"
        body = b'''<a class="product-box-link-box" href="/outside.html"></a>
        <main class="js-search-page" data-query="0000000000017">
          <div id="snippet--productBoxList">
            <a class="product-box-link-box" href="/synthetic-black.html?utm_source=synthetic"></a>
            <a class="product-box-link-box" href="/synthetic-black.html"></a>
            <a class="product-box-link-box" href="/synthetic-grey"></a>
            <a class="product-box-link-box" href="/synthetic-white.html?variant=other"></a>
            <a class="product-box-link-box" href="https://other.example/synthetic.html"></a>
          </div>
        </main>'''
        self.assertEqual(links(shop, body, barcode), [f"https://{shop}/synthetic-black.html", f"https://{shop}/synthetic-grey"])
        with self.assertRaises(ValueError):
            links(shop, body, "0000000000024")
        empty = b'''<main class="js-search-page" data-query="0000000000017">
          <div class="search-page-no-results" data-query="0000000000017"></div>
        </main>'''
        self.assertEqual(links(shop, empty, barcode), [])

    def test_flamaro_catalog_stays_in_search_results_for_the_requested_query(self):
        body = b'''<a class="item-link" href="/outside.html"></a>
        <main><h1>V&#253;sledky vyhled&#225;v&#225;n&#237; "Weber Test"</h1><div id="items">
          <a class="item-link" href="/synthetic-black.html"></a>
          <a class="item-link" href="/synthetic-black.html?utm_source=duplicate"></a>
          <a class="item-link" href="/synthetic-white.html?variant=other"></a>
          <a class="item-link" href="https://other.example/product.html"></a>
        </div></main>'''
        self.assertEqual(links("www.flamaro.cz", body, "Weber Test"), ["https://www.flamaro.cz/synthetic-black.html"])
        with self.assertRaises(ValueError):
            links("www.flamaro.cz", body, "Another query")

    async def test_flamaro_title_search_rechecks_exact_gtin_before_suggesting(self):
        host = "www.flamaro.cz"
        match = f"https://{host}/synthetic-black.html"
        wrong = f"https://{host}/synthetic-white.html"
        barcode = "0000000000017"
        offer = {"name": "Synthetic", "price": "249.90", "currency": "CZK", "availability": "in_stock"}
        search = AsyncMock(side_effect=[[], [wrong, match]])
        fetcher = AsyncMock(side_effect=[
            {"status": "ok", "http_status": 200, "retry_after": 0, "gtin": "0000000000024", "offer": offer},
            {"status": "ok", "http_status": 200, "retry_after": 0, "gtin": barcode, "offer": offer},
        ])
        server = PreviewServer("/tmp/not-used.sock", ingress_uid=1000, fetcher=fetcher)
        server.search_catalog = search
        found, suggestion = await server.find_in_shop(host, barcode, AsyncMock(return_value="Weber Test"))
        self.assertTrue(found)
        self.assertEqual(suggestion["url"], match)
        self.assertEqual([call.args for call in search.await_args_list], [(host, barcode), (host, "Weber Test")])
        self.assertEqual([call.args[0]["url"] for call in fetcher.await_args_list], [wrong, match])

    async def test_datart_search_retries_standard_barcode_padding_and_rechecks_the_variant(self):
        host = "www.datart.cz"
        url = f"https://{host}/synthetic-black.html"
        original = "0000000000017"
        search = AsyncMock(side_effect=[[], [url]])
        fetcher = AsyncMock(return_value={"status": "ok", "http_status": 200, "retry_after": 0, "gtin": original,
                                          "offer": {"name": "Synthetic", "price": "249.90", "currency": "CZK", "availability": "in_stock"}})
        server = PreviewServer("/tmp/not-used.sock", ingress_uid=1000, fetcher=fetcher)
        server.search_catalog = search
        title = AsyncMock()
        found, offer = await server.find_in_shop(host, "0" + original, title)
        self.assertTrue(found)
        self.assertEqual(offer["url"], url)
        self.assertEqual([call.args for call in search.await_args_list], [(host, "0" + original), (host, original)])
        title.assert_not_awaited()

    async def test_offer_search_verifies_matches_and_does_not_visit_attached_shops(self):
        origin = "https://www.momenti.cz/synthetic/"
        match = "https://www.ifantazie.cz/match/"
        wrong = "https://www.ifantazie.cz/wrong/"
        barcode = "0000000000017"
        async def fetch(payload, **_):
            url = payload["url"]
            return {"status": "ok", "http_status": 200, "retry_after": 0,
                    "gtin": "0000000000024" if url == wrong else barcode,
                    "offer": {"sku": "SYNTHETIC", "name": "Syntetická pánev 24 cm",
                              "price": "100.00", "currency": "CZK", "availability": "in_stock"}}

        async def catalog(payload, **_):
            if payload["shop"] == "roborock.cz":
                return {"http_status": 429, "retry_after": 20, "urls": None}
            urls = [wrong, match] if payload["shop"] == "www.ifantazie.cz" and payload["query"] == "pánev 24 cm" else []
            return {"http_status": 200, "retry_after": 0, "urls": urls}

        catalogs = AsyncMock(side_effect=catalog)
        server = PreviewServer("/tmp/not-used.sock", ingress_uid=1000, clock=lambda: 100,
                               fetcher=AsyncMock(side_effect=fetch), catalog_fetcher=catalogs)
        server.query_for = AsyncMock(return_value="pánev 24 cm")
        command = request(origin) | {"operation": "web.find_offers", "arguments": {
            "url": origin, "existing_shops": ["www.fabini.cz"], "sku": "SYNTHETIC"}}
        result = await server.respond(command)
        self.assertFalse(result["committed"])
        self.assertEqual(result["data"], {"status": "ready", "checked_shops": 6, "total_shops": 7, "offers": [
            {"url": match, "name": "Syntetická pánev 24 cm", "price": "100.00", "availability": "in_stock"}]})
        self.assertNotIn("www.fabini.cz", [call.args[0]["shop"] for call in catalogs.await_args_list])
        self.assertEqual([call.args[0]["query"] for call in catalogs.await_args_list
                          if call.args[0]["shop"] == "www.kulina.cz"], [barcode])
        self.assertEqual(server.retry_until["roborock.cz"], 86500)
        self.assertEqual((await server.respond(command))["data"], {"status": "retry_later"})

    async def test_offer_search_rejects_replaced_source_without_catalog_or_model_calls(self):
        fetcher = AsyncMock(return_value={"status": "ok", "http_status": 200, "retry_after": 0,
                                          "gtin": "0000000000017", "offer": {"sku": "CURRENT"}})
        catalog = AsyncMock()
        server = PreviewServer("/tmp/not-used.sock", ingress_uid=1000, fetcher=fetcher, catalog_fetcher=catalog)
        server.query_for = AsyncMock()
        args = {"url": "https://www.momenti.cz/synthetic/", "existing_shops": [], "sku": "PREVIOUS"}
        self.assertEqual(await server.find_offers(args), {"status": "source_changed"})
        catalog.assert_not_awaited()
        server.query_for.assert_not_awaited()

    def test_terra_offer_query_can_only_reuse_public_title_words(self):
        client = Mock()
        generate = client.chat.completions.create
        choice = SimpleNamespace(finish_reason="stop", message=SimpleNamespace(tool_calls=[], content="Synthetic 24 cm"))
        generate.return_value = SimpleNamespace(choices=[choice])
        self.assertEqual(suggest_discovery(client, "Synthetic pánev 24 cm"), {"query": "Synthetic 24 cm"})
        sent = generate.call_args.kwargs
        self.assertEqual(sent["tools"], [])
        self.assertEqual(sent["model"], "gpt-6.1-terra")
        choice.message.content = "Synthetic 24 cm private"
        self.assertEqual(suggest_discovery(client, "Synthetic pánev 24 cm"), {"query": None})

    def test_category_login_uses_latest_explicit_wishlist_grant_on_pinned_origin(self):
        origin = "https://provider.example/route"
        good = {"label": "wishlist", "auth_type": "oauth", "source": "manual:oauth", "id": "new",
                "access_token": "synthetic"}
        entries = [good | {"id": "old"}, good, good | {"base_url": "https://different.example"},
                   good | {"label": "personal"}, good | {"source": "singleton"}]
        self.assertEqual(category_login("openai-codex", origin, entries), good)
        self.assertIsNone(category_login("openai-codex", origin, entries[2:]))

    async def test_category_only_accepts_public_title_and_checks_taxonomy(self):
        backend = AsyncMock()
        backend.interpret.return_value = {"category": "home"}
        clock = 100
        server = CategoryServer("/tmp/not-used.sock", client_uid=1000, backend=backend, clock=lambda: clock)
        request_ = {"name": "Pánev"}
        with self.assertRaises(ValueError):
            await server.respond(request_ | {"url": "https://example.com"})
        self.assertEqual(await server.respond(request_), {"category": "home"})
        self.assertEqual(await server.respond(request_), {"category": None})
        backend.interpret.assert_awaited_once_with(request_, category=True)
        clock += 6
        backend.interpret.return_value = {"category": "anything-else"}
        self.assertEqual(await server.respond(request_), {"category": None})

    def test_category_model_request_uses_no_tools_and_only_the_title(self):
        client = Mock()
        generate = client.chat.completions.create
        choice = SimpleNamespace(finish_reason="stop", message=SimpleNamespace(tool_calls=[], content="home"))
        generate.return_value = SimpleNamespace(choices=[choice])
        self.assertEqual(suggest_category(client, "Pánev"), {"category": "home"})
        sent = generate.call_args.kwargs
        self.assertEqual(sent["messages"][1]["role"], "user")
        self.assertEqual(json.loads(sent["messages"][1]["content"]), {"name": "Pánev"})
        self.assertEqual(sent["tools"], [])
        self.assertEqual(sent["model"], "gpt-6.1-terra")
        self.assertEqual(sent["extra_body"], {"reasoning": {"enabled": False}})
        for title, category in (("Nerezová pánev", "kitchen"), ("Bavlněné tričko", "clothing")):
            with self.subTest(category=category):
                choice.message.content = category
                self.assertEqual(suggest_category(client, title), {"category": category})
                self.assertIn(category, sent["messages"][0]["content"])
        choice.message.content = "home and gifts"
        self.assertEqual(suggest_category(client, "Pánev"), {"category": None})

    async def test_invalid_worker_price_never_reaches_preview(self):
        for price, currency in (("100000000.00", "CZK"), ("0.00", "CZK"), ("10.00", "EUR")):
            fetcher = AsyncMock(return_value={"status": "ok", "http_status": 200, "retry_after": 0,
                                "offer": {"name": "Synthetic", "availability": "in_stock",
                                          "price": price, "currency": currency}})
            server = PreviewServer("/tmp/not-used.sock", ingress_uid=1000, fetcher=fetcher)
            response = await server.respond(request("https://www.momenti.cz/synthetic/"))
            self.assertEqual(response["data"], {"status": "unavailable"})

    async def test_socket_returns_partial_offer_and_validates_peer(self):
        outcome = {"status": "ok", "http_status": 200, "retry_after": 0,
                   "offer": {"name": "Syntetický produkt", "price": None, "availability": "out_of_stock"}}
        fetcher = AsyncMock(return_value=outcome)
        url = "https://www.intimissimi.com/cz/product/example.html"
        with TemporaryDirectory() as root:
            path = Path(root) / "request.sock"
            server = PreviewServer(path, ingress_uid=os.getuid(), fetcher=fetcher)
            await server.start()
            try:
                endpoint = {"socket": str(path), "service_uid": os.getuid()}
                result = await asyncio.to_thread(exchange, endpoint, request(url))
                self.assertFalse(result["committed"])
                self.assertEqual(result["data"], {"status": "ready", "name": "Syntetický produkt",
                                                  "price": None, "availability": "out_of_stock", "result_token": "1" * 32})
                fetcher.assert_awaited_once_with({"url": url, "adapter": "intimissimi-public-price-v1"},
                                                timeout=8, preview=True)
                server.ingress_uid = os.getuid() + 1
                denied = await asyncio.to_thread(exchange, endpoint, request(url))
                self.assertEqual(denied["code"], "denied")
            finally:
                await server.close()

    async def test_category_and_preview_photo_use_only_verified_cached_metadata(self):
        item = "https://www.fabini.cz/products/synthetic"
        picture = "https://cdn.shopify.com/s/files/1/0000/0000/0001/files/synthetic.png"
        fetcher = AsyncMock(return_value={"status": "ok", "http_status": 200, "retry_after": 0,
                                          "image_url": picture, "offer": {
                                              "name": "Syntetická pánev", "price": "199.00", "currency": "CZK", "availability": "in_stock"}})
        images = AsyncMock(return_value={"mime": "image/png", "body": PNG})
        with TemporaryDirectory() as root:
            server = PreviewServer(Path(root) / "request.sock", ingress_uid=os.getuid(), fetcher=fetcher,
                                   category_endpoint={}, image_fetcher=images)
            server.category_for = AsyncMock(return_value="kitchen")
            await server.start()
            try:
                endpoint = {"socket": str(server.path), "service_uid": os.getuid()}
                data = (await asyncio.to_thread(exchange, endpoint, request(item)))["data"]
                server.category_for.assert_not_awaited()
                self.assertEqual(data["category_token"], "1" * 32)
                self.assertEqual(data["image"], "/wishlist/api/image/p/" + "1" * 32)
                category = request(item) | {"operation": "web.preview_category", "arguments": {"token": data["category_token"]}}
                self.assertEqual((await server.respond(category))["data"]["category"], "kitchen")
                self.assertIsNone((await server.respond(category))["data"]["category"])
                server.category_for.assert_awaited_once_with("Syntetická pánev")
                photo = request(item) | {"operation": "web.preview_image", "arguments": {"token": "1" * 32}}
                for _ in range(2):
                    result = await asyncio.to_thread(exchange, endpoint, photo, response_limit=IMAGE_FRAME_LIMIT)
                    self.assertEqual(image_content(result["data"]), (b64decode(PNG), "image/png"))
                images.assert_awaited_once_with({"shop": "www.fabini.cz", "url": picture}, timeout=3)
                result = await server.respond(photo | {"arguments": {"shop": "www.momenti.cz", "url": picture}})
                self.assertEqual(result["data"], {})
                self.assertIsNone(image_content({"mime": "image/jpeg", "body": PNG}))
            finally:
                await server.close()

    async def test_alza_stock_enriches_a_preview_and_preserves_price_on_error(self):
        url = "https://www.alza.cz/synthetic?dq=100000000"
        offer = {"name": "Syntetický produkt", "price": "127.00", "currency": "CZK", "availability": "unknown"}
        fetcher = AsyncMock(return_value={"status": "ok", "http_status": 200, "retry_after": 0, "offer": offer})
        endpoint = {"socket": "/tmp/synthetic-browser.sock", "service_uid": 2001}
        for browser_result, expected in (
                ({"http_status": 200, "retry_after": 0, "availability": "out_of_stock"}, "out_of_stock"),
                ({"http_status": 403, "retry_after": 0, "availability": "in_stock"}, "unknown"),
                (TimeoutError(), "unknown")):
            with self.subTest(browser_result=browser_result):
                server = PreviewServer("/tmp/not-used.sock", ingress_uid=1000, fetcher=fetcher,
                                       alza_history_enabled=True, alza_stock_browser=endpoint)
                with patch("scripts.wishlist_collector.request", side_effect=[browser_result]) as read:
                    data = (await server.respond(request(url)))["data"]
                read.assert_awaited_once_with(endpoint, {"protocol_version": 1, "operation": "browser.alza_stock",
                                                         "url": url}, timeout=14)
                self.assertEqual((data["price"], data["availability"]), ("127.00", expected))
                self.assertEqual(offer["availability"], "unknown")
        known = AsyncMock(return_value=fetcher.return_value | {"offer": offer | {"availability": "in_stock"}})
        server = PreviewServer("/tmp/not-used.sock", ingress_uid=1000, fetcher=known,
                               alza_history_enabled=True, alza_stock_browser=endpoint)
        with patch("scripts.wishlist_collector.request") as read:
            self.assertEqual((await server.respond(request(url)))["data"]["availability"], "in_stock")
        read.assert_not_called()

    async def test_opted_in_alza_returns_a_read_only_preview_without_source_or_history(self):
        url = "https://www.alza.cz/maxi/synthetic-d100000000.htm"
        picture = "https://image.alza.cz/products/SYN-1/SYN-1.jpg"
        fetcher = AsyncMock(return_value={"status": "ok", "http_status": 200, "retry_after": 0,
                                          "offer": {"name": "Syntetický produkt", "price": "127.00", "currency": "CZK", "availability": "unknown"},
                                          "image_url": picture,
                                          "original_price": "169.00", "discount_code": "SYNTHETIC10",
                                          "history": [["2026-11-24", "127.00"]]})
        images = AsyncMock(return_value={"mime": "image/png", "body": PNG})
        server = PreviewServer("/tmp/not-used.sock", ingress_uid=1000, fetcher=fetcher,
                               alza_history_enabled=True, image_fetcher=images)
        result = await server.respond(request(url))
        self.assertFalse(result["committed"])
        self.assertEqual(result["data"], {"status": "ready", "name": "Syntetický produkt", "price": "127.00",
                                          "availability": "unknown", "original_price": "169.00",
                                          "discount_code": "SYNTHETIC10", "result_token": "1" * 32,
                                          "usual_price_cents": 12700, "usual_days": 1, "image": "/wishlist/api/image/p/" + "1" * 32})
        fetcher.assert_awaited_once_with({"url": url, "adapter": "alza-history-v1"}, timeout=8, preview=True)
        self.assertEqual(image_content(await server.preview_image({"token": "1" * 32})), (b64decode(PNG), "image/png"))
        images.assert_awaited_once_with({"shop": "www.alza.cz", "url": picture}, timeout=3)

    async def test_preview_result_is_bound_to_the_shown_link_and_expires(self):
        url = "https://www.momenti.cz/synthetic/"
        outcome = {"status": "ok", "reason": "structured_offer_candidate", "http_status": 200, "retry_after": 0,
                   "offer": {"name": "Synthetic", "sku": "1", "price": "12.00", "currency": "CZK",
                             "availability": "in_stock", "conditions_verification": "not_verified"}}
        clock = [100]
        server = PreviewServer("/tmp/not-used.sock", ingress_uid=1000, clock=lambda: clock[0],
                               fetcher=AsyncMock(return_value=outcome | {"variant_url": url + "exact/"}))

        async def saved(link, token="1" * 32):
            reply = await server.respond(request(url) | {"operation": "web.preview_result",
                                                         "arguments": {"token": token, "url": link}})
            return reply["data"]

        self.assertEqual((await server.respond(request(url)))["data"]["result_token"], "1" * 32)
        expected = {"adapter": "momenti-microdata-v1", "result": outcome}
        self.assertEqual(await saved(url + "exact/"), expected)
        self.assertEqual(await saved(url + "exact/"), expected)
        self.assertEqual(await saved(url), {})
        self.assertEqual(await saved(url + "exact/", "2" * 32), {})
        clock[0] += 900
        self.assertEqual(await saved(url + "exact/"), {})
        with self.assertRaisesRegex(ValueError, "result_arguments"):
            await saved(url, "short")

    async def test_address_admission_and_shop_retry_after(self):
        fetcher = AsyncMock(return_value={"status": "blocked", "http_status": 429, "retry_after": 180})
        clock = 100
        server = PreviewServer("/tmp/not-used.sock", ingress_uid=1000, fetcher=fetcher, clock=lambda: clock)
        for url in ("https://somewhere.example/item", "https://www.alza.cz/example.htm"):
            self.assertEqual((await server.respond(request(url)))["data"]["status"], "unsupported")
        for url in ("http://www.fabini.cz/product", "https://www.fabini.cz@localhost/item", "https://127.0.0.1/item"):
            with self.assertRaises(ValueError):
                await server.respond(request(url))
        fetcher.assert_not_awaited()
        url = "https://www.fabini.cz/products/example"
        self.assertEqual((await server.respond(request(url)))["data"]["status"], "retry_later")
        clock += 3600
        self.assertEqual((await server.respond(request(url + "-other")))["data"]["status"], "retry_later")
        fetcher.assert_awaited_once()
        clock += 86400
        await server.respond(request(url))
        self.assertEqual(fetcher.await_count, 2)
