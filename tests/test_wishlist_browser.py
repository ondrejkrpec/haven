"""Alza display price and bounded peer/browser/egress boundaries; no external access."""

import asyncio
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from scripts.wishlist_alza import public_offer
from scripts.wishlist_browser import BrowserServer, validate_admission, validate_browser_result
from scripts.wishlist_collector import request, validate_endpoint
from scripts.wishlist_egress import Broker, VILGAIN_VERIFICATION_HOST, authority
from scripts.wishlist_extract import ExtractionError
from scripts import wishlist_process as processes
from scripts import wishlist_egress as egress
from scripts import wishlist_browser as browser_module
from tests.test_wishlist_fetch import alza_page, product

URL = "https://www.alza.cz/synthetic-product-d100000000.htm"


def admission():
    return {"protocol_version": 1, "operation": "browser.fetch", "url": URL,
        "job": {"job_id": "a" * 32, "attempt_id": "b" * 32, "offer_id": "wo_synthetic",
                "generation": 1, "entry_version": 1, "adapter": "alza-public-price-v1",
                "url_sha256": hashlib.sha256(URL.encode()).hexdigest()}}


class PriceTests(unittest.TestCase):
    def record(self, **fields):
        return product(url=URL, itemCondition="https://schema.org/NewCondition", **fields)

    def test_visible_whole_crown_price_is_checked_against_structured_rounding(self):
        result = public_offer(alza_page(self.record(price="466.65"), display="467,-"), URL)
        self.assertEqual(result["price"], "467.00")
        self.assertEqual(result["sku"], "SYNTHETIC-2")
        self.assertEqual(result["conditions_verification"], "not_verified")

    def test_decimal_and_grouped_prices_exclude_strike_vat_and_other_products(self):
        html = alza_page(self.record(price="1234.50"), display="1\u00a0234,50")
        html += b'<span data-slot="pb-price">1,-</span>'
        self.assertEqual(public_offer(html, URL)["price"], "1234.50")

    def test_mismatches_ambiguous_primary_boxes_and_conditional_prices_are_refused(self):
        cases = [alza_page(self.record(), display="100,-"), alza_page(self.record(), display="0,-"),
                 alza_page(self.record(), classes="ads-pb--member"),
                 alza_page(self.record(), extra="Cena s kódem KUPON"),
                 alza_page(self.record(), extra="Cena pro AlzaPlus"),
                 alza_page(self.record()) * 2,
                 alza_page(self.record(validForMemberTier="club"))]
        for html in cases:
            with self.subTest(html=html[:80]), self.assertRaises(ExtractionError):
                public_offer(html, URL)

    def test_wrong_variant_or_missing_condition_cannot_become_a_public_price(self):
        for record in (product(url=URL), product(url="https://www.alza.cz/other-d100000001.htm", itemCondition="NewCondition")):
            with self.assertRaises(ExtractionError):
                public_offer(alza_page(record), URL)


class ContractTests(unittest.TestCase):
    def test_browser_endpoint_is_explicit_and_separate(self):
        endpoint = {"socket": "/run/synthetic-domain/request.sock", "service_uid": 2001,
                    "browser": {"socket": "/run/synthetic-browser/request.sock", "service_uid": 2002}}
        self.assertEqual(validate_endpoint(endpoint), endpoint)
        for update in ({"service_uid": 2001}, {"service_uid": True}, {"socket": endpoint["socket"]}, {"extra": True}):
            invalid = deepcopy(endpoint)
            invalid["browser"].update(update)
            with self.assertRaises(ValueError):
                validate_endpoint(invalid)

    def test_browser_only_accepts_bound_alza_jobs(self):
        validate_admission(admission())
        for url in ("https://127.0.0.1/private", "https://other.example/item", "http://www.alza.cz/item",
                    "https://user:password@www.alza.cz/item", URL + "#fragment"):
            invalid = admission()
            invalid["url"] = url
            invalid["job"]["url_sha256"] = hashlib.sha256(url.encode()).hexdigest()
            with self.assertRaises(ValueError):
                validate_admission(invalid)
        invalid = admission()
        invalid["job"]["url_sha256"] = "0" * 64
        with self.assertRaises(ValueError):
            validate_admission(invalid)

    def test_alza_stock_accepts_only_exact_catalog_links(self):
        message = {"protocol_version": 1, "operation": "browser.alza_stock", "url": URL}
        validate_admission(message)
        validate_admission(message | {"url": "https://www.alza.cz/synthetic?dq=100000000"})
        for url in (URL + "?selected=used", "https://www.alza.cz/search.htm", URL.replace("www.", "m.")):
            with self.assertRaises(ValueError):
                validate_admission(message | {"url": url})


    def test_connect_authority_is_not_a_general_proxy(self):
        valid = b"CONNECT www.alza.cz:443 HTTP/1.1\r\nHost: www.alza.cz:443\r\n\r\n"
        self.assertEqual(authority(valid), "www.alza.cz")
        for host in ("vilgain.cz", VILGAIN_VERIFICATION_HOST, "roborock.cz", "www.fabini.cz"):
            self.assertEqual(authority(valid.replace(b"www.alza.cz", host.encode())), host)
        for raw in (valid.replace(b"www.alza.cz", b"127.0.0.1"), valid.replace(b":443", b":80"),
                    valid.replace(b"Host: www.alza.cz:443", b"Host: other.example:443"),
                    valid.replace(b"CONNECT", b"GET"), valid + b"x" * 8192,
                    b"CONNECT www.alza.cz:443 HTTP/1.1\r\nHost: www.alza.cz:443\r\nHost: www.alza.cz:443\r\n\r\n"):
            with self.assertRaises(ValueError):
                authority(raw)

    def test_vilgain_preview_requires_a_product_url_and_same_variant_response(self):
        command = {"protocol_version": 1, "operation": "browser.preview", "url": "https://vilgain.cz/synthetic"}
        self.assertEqual(validate_admission(command), "vilgain.cz")
        for url in (URL, "https://vilgain.cz/", "https://vilgain.cz/synthetic?checkout=yes"):
            with self.assertRaises(ValueError):
                validate_admission(command | {"url": url})
        result = {"status": "ok", "reason": "structured_offer_candidate", "http_status": 200, "retry_after": 0,
                  "offer": {"name": "Synthetic", "sku": "10001", "price": "12.00", "currency": "CZK",
                            "availability": "in_stock", "conditions_verification": "not_verified"},
                  "variant_url": "https://vilgain.cz/synthetic/small-10001"}
        validate_browser_result(result, command)
        with self.assertRaises(ValueError):
            validate_browser_result(result | {"variant_url": "https://vilgain.cz/other/small-10001"}, command)


    def test_roborock_browser_accepts_only_products_or_a_catalog_query(self):
        url = "https://roborock.cz/products/synthetic"
        command = {"protocol_version": 1, "operation": "browser.preview", "url": url}
        self.assertEqual(validate_admission(command), "roborock.cz")
        self.assertEqual(validate_admission(command | {"url": url + "?variant=1001"}), "roborock.cz")
        for product_url in (url + "?checkout=true", url.replace(".cz", ".com"), "https://roborock.cz/cart"):
            with self.assertRaises(ValueError):
                validate_admission(command | {"url": product_url})
        catalog = {"protocol_version": 1, "operation": "browser.catalog", "shop": "roborock.cz", "query": "1234567890128"}
        self.assertEqual(validate_admission(catalog), "roborock.cz")
        with self.assertRaises(ValueError):
            validate_admission(catalog | {"query": "https://other.invalid"})
        validate_browser_result({"http_status": 200, "retry_after": 0, "urls": [url]}, catalog)
        with self.assertRaises(ValueError):
            validate_browser_result({"http_status": 200, "retry_after": 0, "urls": ["https://other.invalid"]}, catalog)


class AlzaStockTests(unittest.IsolatedAsyncioTestCase):
    async def test_stock_comes_from_visible_label_for_the_same_variant(self):
        url = "https://www.alza.cz/synthetic?dq=100000000"
        response = Mock(status=200, headers={})
        for labels, expected in (
                (["Skladem > 5\xa0ks"], "in_stock"),
                (["Momentálně nedostupné"], "out_of_stock"),
                (["Skladem 5 ks u dodavatele"], "backorder"),
                (["Na objednávku"], "backorder"),
                (["Skladem 5 ks", "Momentálně nedostupné"], "unknown")):
            with self.subTest(labels=labels):
                label = Mock(wait_for=AsyncMock(), all_inner_texts=AsyncMock(return_value=labels))
                page = Mock(url=url, goto=AsyncMock(return_value=response), locator=Mock(return_value=label))
                result = await browser_module.read_alza_stock(page, url)
                self.assertEqual(result["availability"], expected)
                label.wait_for.assert_awaited_once()
        page.url = url.replace("100000000", "100000001")
        page.locator.reset_mock()
        self.assertEqual((await browser_module.read_alza_stock(page, url))["availability"], "unknown")
        page.locator.assert_not_called()

    async def test_stock_http_error_preserves_retry_after(self):
        page = Mock(goto=AsyncMock(return_value=Mock(status=429, headers={"retry-after": "120"})))
        self.assertEqual(await browser_module.read_alza_stock(page, URL),
                         {"http_status": 429, "retry_after": 120, "availability": "unknown"})


class RoborockBrowserTests(unittest.IsolatedAsyncioTestCase):
    async def test_shop_retry_after_is_returned_without_reading_the_body(self):
        url = "https://roborock.cz/products/synthetic"
        page = AsyncMock()
        response = page.goto.return_value
        response.status, response.url, response.headers = 429, url, {"retry-after": "120"}
        result = await browser_module.read_shopify(page, "roborock.cz", url, preview=True, catalog=False)
        self.assertEqual((result["status"], result["http_status"], result["retry_after"]), ("blocked", 429, 120))
        response.body.assert_not_awaited()


class FabiniBrowserTests(unittest.IsolatedAsyncioTestCase):
    host = "www.fabini.cz"
    base = "https://www.fabini.cz/products/synthetic"
    variant = base + "?variant=1001"

    def test_browser_binds_catalog_and_collection_to_the_shop_and_url(self):
        command = admission()
        command["url"] = self.variant
        command["job"].update(adapter="fabini-jsonld-v1", url_sha256=hashlib.sha256(self.variant.encode()).hexdigest())
        self.assertEqual(validate_admission(command), self.host)
        for url in (self.base + "?variant=1002", self.variant.replace(self.host, "roborock.cz")):
            with self.assertRaises(ValueError):
                validate_admission(command | {"url": url})
        command["job"]["adapter"] = "roborock-cz-shopify-v1"
        with self.assertRaises(ValueError):
            validate_admission(command)
        preview = {"protocol_version": 1, "operation": "browser.preview"}
        self.assertEqual(validate_admission(preview | {"url": self.variant + "&utm_source=sale"}), self.host)
        for suffix in ("?cart=1", "?variant=1001&variant=1002", "?variant=invalid"):
            with self.assertRaises(ValueError):
                validate_admission(preview | {"url": self.base + suffix})
        catalog = {"protocol_version": 1, "operation": "browser.catalog", "shop": self.host, "query": "Synthetic"}
        self.assertEqual(validate_admission(catalog), self.host)
        with self.assertRaises(ValueError):
            validate_admission(catalog | {"shop": "other.invalid"})
        with self.assertRaises(ValueError):
            validate_browser_result({"http_status": 200, "retry_after": 0,
                                     "urls": [self.variant.replace(self.host, "roborock.cz")]}, catalog)

    async def test_preview_and_collection_require_the_same_single_variant_and_public_price(self):
        page = AsyncMock()
        response = page.goto.return_value
        response.status, response.headers = 200, {"content-type": "text/html"}
        record = product(url=self.variant) | {"url": self.base, "gtin13": "1234567890128"}

        async def read(url, records, preview=False):
            response.url = url
            response.body.return_value = (f'<link rel="canonical" href="{self.base}">' +
                                          '<script type="application/ld+json">' + json.dumps(records) + '</script>').encode()
            return await browser_module.read_shopify(page, self.host, url, preview=preview, catalog=False)

        preview = await read(self.base, record, True)
        self.assertEqual(preview["variant_url"], self.variant)
        self.assertEqual(preview["offer"]["price"], "249.90")
        self.assertIn("gtin", preview)
        validate_browser_result(preview, {"operation": "browser.preview", "url": self.base})
        for url in (self.base, self.variant):
            result = await read(url, record)
            self.assertEqual(result["offer"], preview["offer"])
            self.assertNotIn("variant_url", result)
        other = product(url=self.base + "?variant=1002") | {"url": self.base}
        for url, records in ((self.base, [record, other]), (self.variant, other),
                             (self.variant, product(url=self.variant, price="0.00")),
                             (self.variant, product(url=self.variant, validForMemberTier="club"))):
            self.assertEqual((await read(url, records))["reason"], "offer_unverified")

    async def test_discovery_serializes_both_catalogs_on_the_single_browser(self):
        from scripts.wishlist_product_preview import PreviewServer
        active = False

        async def catalog(endpoint, command, **kwargs):
            nonlocal active
            self.assertFalse(active)
            active = True
            await asyncio.sleep(0)
            active = False
            return {"http_status": 200, "retry_after": 0, "urls": ["https://" + command["shop"] + "/products/test"]}

        server = PreviewServer("/tmp/synthetic.sock", ingress_uid=1000, fabini_browser={}, roborock_browser={})
        shops = (self.host, "roborock.cz")
        with patch("scripts.wishlist_product_preview.socket_request", side_effect=catalog):
            results = await asyncio.gather(*(server.search_catalog(shop, "synthetic") for shop in shops))
        self.assertEqual(results, [["https://" + shop + "/products/test"] for shop in shops])

    async def test_browser_rate_limit_is_shared_by_shop_without_a_second_transport(self):
        from scripts.wishlist_collector import collect
        from scripts.wishlist_product_preview import PreviewServer
        page = AsyncMock()
        response = page.goto.return_value
        response.status, response.url, response.headers = 429, self.variant, {"retry-after": "120"}
        blocked = await browser_module.read_shopify(page, self.host, self.variant, preview=False, catalog=False)
        response.body.assert_not_awaited()
        self.assertEqual((blocked["reason"], blocked["retry_after"]), ("source_http_429", 120))
        endpoint = {"socket": "/tmp/synthetic-browser.sock", "service_uid": 2001}
        direct = AsyncMock()
        server = PreviewServer("/tmp/synthetic.sock", ingress_uid=1000, fetcher=direct, fabini_browser=endpoint)
        command = {"protocol_version": 1, "operation": "web.preview", "request_id": "1" * 32,
                   "arguments": {"url": self.variant}}
        with patch("scripts.wishlist_product_preview.socket_request", return_value=blocked) as read:
            for _ in range(2):
                self.assertEqual((await server.respond(command))["data"]["status"], "retry_later")
            read.assert_awaited_once_with(endpoint, {"protocol_version": 1, "operation": "browser.preview",
                                                    "url": self.variant}, timeout=10)
        self.assertTrue(server.reserve_host("roborock.cz"))
        job = admission()["job"] | {"adapter": "fabini-jsonld-v1",
                                    "url_sha256": hashlib.sha256(self.variant.encode()).hexdigest()}
        replies = [{"code": "ok", "job": job, "url": self.variant}, blocked, {"code": "ok"}]
        with patch("scripts.wishlist_collector.request", side_effect=replies) as send:
            await collect({"fabini_browser": endpoint}, maximum=1, fetcher=direct)
            self.assertEqual(send.await_args_list[1].args, (endpoint, {"protocol_version": 1, "operation": "browser.fetch",
                                                                      "url": self.variant, "job": job}))
            self.assertEqual(send.await_args_list[2].args[1]["result"], blocked)
        direct.assert_not_awaited()


class EgressTests(unittest.IsolatedAsyncioTestCase):
    async def test_both_per_tunnel_and_shared_byte_limits_stop_before_forwarding(self):
        class Writer:
            data = b""
            def write(self, data):
                self.data += data
            async def drain(self):
                pass
        for tunnel_limit, window_limit in ((4, 20), (20, 4)):
            reader = asyncio.StreamReader()
            reader.feed_data(b"SYNTHETIC")
            reader.feed_eof()
            writer = Writer()
            with patch.object(egress, "MAX_TUNNEL", tunnel_limit), patch.object(egress, "MAX_WINDOW_BYTES", window_limit):
                with self.assertRaises(ValueError):
                    await egress.relay(reader, writer, [0], [0])
            self.assertEqual(writer.data, b"")

    async def test_real_broker_authenticates_before_resolving_and_pins_the_checked_endpoint(self):
        with tempfile.TemporaryDirectory(prefix="hw3-eg-") as temporary:
            root = Path(temporary)
            root.chmod(0o700)
            received = []
            async def echo(reader, writer):
                try:
                    data = await reader.readexactly(4)
                    received.append(data)
                    writer.write(data)
                    await writer.drain()
                finally:
                    writer.close()
                    await writer.wait_closed()
            upstream = await asyncio.start_server(echo, "127.0.0.1", 0)
            endpoint = upstream.sockets[0].getsockname()
            broker = Broker(root / "proxy.sock", client_uid=os.getuid())
            await broker.start()
            try:
                # Only the resolver is doubled to reach a local synthetic echo server.
                with patch("scripts.wishlist_egress.resolve", return_value=(socket.AF_INET, socket.SOCK_STREAM,
                           socket.IPPROTO_TCP, "", endpoint)) as resolve:
                    reader, writer = await asyncio.open_unix_connection(str(broker.path))
                    writer.write(b"CONNECT www.alza.cz:443 HTTP/1.1\r\nHost: www.alza.cz:443\r\n\r\n")
                    await writer.drain()
                    self.assertIn(b"200", await reader.readuntil(b"\r\n\r\n"))
                    writer.write(b"TEST")
                    await writer.drain()
                    self.assertEqual(await reader.readexactly(4), b"TEST")
                    writer.close()
                    await writer.wait_closed()
                    resolve.assert_called_once_with("www.alza.cz")
                self.assertEqual(received, [b"TEST"])
            finally:
                await broker.close()
                upstream.close()
                await upstream.wait_closed()
            denied = Broker(root / "denied.sock", client_uid=os.getuid() + 1)
            await denied.start()
            try:
                with patch("scripts.wishlist_egress.resolve", side_effect=AssertionError("no DNS")):
                    reader, writer = await asyncio.open_unix_connection(str(denied.path))
                    self.assertEqual(await reader.read(), b"")
                    writer.close()
                    await writer.wait_closed()
            finally:
                await denied.close()


class WorkerTests(unittest.IsolatedAsyncioTestCase):
    async def test_vilgain_preview_peer_cannot_submit_collection_jobs(self):
        server = BrowserServer({"socket": "/tmp/not-used.sock", "socket_gid": 2001, "client_uid": 2002,
                                "preview_uid": 2003}, None)
        command = {"protocol_version": 1, "operation": "browser.preview", "url": "https://vilgain.cz/synthetic"}
        server.respond = AsyncMock(return_value={"result": "synthetic"})
        self.assertTrue(server.allows_peer(2003))
        self.assertFalse(server.allows_peer(2004))
        self.assertEqual((await server.respond_to_peer(admission(), 2003))["code"], "denied")
        self.assertEqual((await server.respond_to_peer(command, 2002))["code"], "denied")
        server.respond.assert_not_awaited()
        self.assertEqual(await server.respond_to_peer(command, 2003), {"result": "synthetic"})

    async def test_real_browser_socket_returns_validated_worker_output_and_checks_server_identity(self):
        with tempfile.TemporaryDirectory(prefix="hw3-bs-") as temporary:
            root = Path(temporary)
            root.chmod(0o700)
            server = BrowserServer({"socket": str(root / "request.sock"), "socket_gid": os.getgid(),
                                    "client_uid": os.getuid(), "python": sys.executable}, root / "config.json")
            endpoint = {"socket": str(server.path), "service_uid": os.getuid()}
            result = {"status": "failed", "reason": "fetch_timeout", "http_status": None, "retry_after": 0}
            create = asyncio.create_subprocess_exec
            environments = []
            async def worker(*args, **kwargs):
                environments.append(kwargs["env"])
                return await create(sys.executable, "-c", "import sys; sys.stdin.read(); print(" + repr(json.dumps(result)) + ")", **kwargs)
            await server.start()
            try:
                with patch("scripts.wishlist_browser.asyncio.create_subprocess_exec", side_effect=worker), \
                        patch.dict(os.environ, {"GH_TOKEN": "SYNTHETIC_DO_NOT_INHERIT"}):
                    self.assertEqual(await request(endpoint, admission()), result)
                    with self.assertRaises(PermissionError):
                        await request({**endpoint, "service_uid": os.getuid() + 1}, admission())
                self.assertEqual(len(environments), 1)
                self.assertNotIn("GH_TOKEN", environments[0])
                self.assertFalse(Path(environments[0]["TMPDIR"]).exists())
            finally:
                await server.close()

    async def test_cancelled_browser_request_kills_and_reaps_its_process_group(self):
        with tempfile.TemporaryDirectory(prefix="hw3-bw-") as temporary:
            root = Path(temporary)
            server = BrowserServer({"socket": str(root / "request.sock"), "socket_gid": os.getgid(),
                                    "client_uid": os.getuid(), "python": sys.executable}, root / "config.json")
            create = asyncio.create_subprocess_exec
            processes = []
            async def sleeper(*args, **kwargs):
                process = await create(sys.executable, "-c", "import time; time.sleep(60)", **kwargs)
                processes.append(process)
                return process
            with patch("scripts.wishlist_browser.asyncio.create_subprocess_exec", side_effect=sleeper):
                task = asyncio.create_task(server.respond(admission()))
                while not processes:
                    await asyncio.sleep(0.005)
                self.assertTrue(server.busy)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertIsNotNone(processes[0].returncode)
                self.assertFalse(server.busy)


class ProcessTests(unittest.TestCase):
    def test_production_daemon_refuses_a_shared_cgroup_or_shared_role_uid(self):
        config = {"client_uid": os.geteuid() + 1, "egress_uid": os.geteuid() + 2}
        old = os.umask(0o077)
        try:
            for managed, roles in ((False, config), (True, {**config, "client_uid": os.geteuid()})):
                with patch.object(browser_module, "load_config", return_value=roles), \
                        patch.object(browser_module, "managed_group", return_value=managed), \
                        patch.object(browser_module, "serve") as serve:
                    self.assertEqual(browser_module.main(["serve", "--config", "/synthetic/config.json"]), 78)
                    serve.assert_not_called()
        finally:
            os.umask(old)

    def process(self, root, pid, parent, start, group):
        path = root / str(pid)
        path.mkdir()
        fields = ["0"] * 24
        fields[0], fields[1], fields[19] = "S", str(parent), str(start)
        (path / "stat").write_text(f"{pid} (synthetic) " + " ".join(fields))
        (path / "cgroup").write_text(group)

    def test_pid_reuse_and_shared_or_other_service_cgroups_are_preserved(self):
        with tempfile.TemporaryDirectory() as temporary:
            proc = Path(temporary)
            (proc / "self").mkdir()
            (proc / "self/cgroup").write_text("0::/user.slice/shared.service\n")
            self.process(proc, 90001, 1, 10, processes.GROUP)
            self.process(proc, 90002, 90001, 20, processes.GROUP)
            self.process(proc, 90003, 1, 30, "0::/system.slice/haven-wishlist-egress.service\n")
            with patch.object(processes.os, "kill") as kill:
                processes.clean_managed_group(proc)
                kill.assert_not_called()
                self.assertEqual(processes.descendants(90001, proc, expected_start=11), {})
                self.assertEqual(processes.descendants(90001, proc, expected_start=10), {90002: 20})
                processes.kill_snapshot({90002: 19}, proc)
                kill.assert_not_called()
                (proc / "self/cgroup").write_text(processes.GROUP)
                processes.clean_managed_group(proc)
                self.assertEqual({call.args[0] for call in kill.call_args_list}, {90001, 90002})


if __name__ == "__main__":
    unittest.main()
