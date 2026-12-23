"""HTTP authorization, CSRF, data separation and request forwarding boundaries."""

import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import Mock, patch

from scripts.wishlist_web_gateway import Application, COOKIE, ROOT
from waitress.proxy_headers import proxy_headers_middleware


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.now = 10000
        config = {"origin": "https://haven.example.ts.net", "owner_login": "owner@example.com"}
        def transport(config, request):
            self.calls.append(request)
            return {"code": "ok", "committed": False, "data": {"entries": []}}
        self.app = Application(config, transport=transport, clock=lambda: self.now)
        self.headers = {"HTTP_HOST": "haven.example.ts.net", "HTTP_TAILSCALE_USER_LOGIN": "owner@example.com"}
        self.cookie = None
        self.csrf = None

    def call(self, path, *, method="GET", payload=None, headers=None, raw=None):
        body = raw if raw is not None else json.dumps(payload or {}).encode()
        env = {**self.headers, "REQUEST_METHOD": method, "PATH_INFO": path,
               "CONTENT_TYPE": "application/json", "CONTENT_LENGTH": str(len(body)), "wsgi.input": io.BytesIO(body),
               "REMOTE_ADDR": "localhost", "SERVER_NAME": "localhost", "SERVER_PORT": "80", "wsgi.url_scheme": "http"}
        if self.cookie:
            env["HTTP_COOKIE"] = self.cookie
        if headers:
            env.update(headers)
        result = {}
        def start(status, response_headers):
            result.update(status=status, headers=dict(response_headers))
        result["body"] = b"".join(self.app(env, start))
        return result

    def bootstrap(self):
        response = self.call("/api/bootstrap")
        self.assertEqual(response["status"], "200 OK")
        self.cookie = response["headers"]["Set-Cookie"].split(";", 1)[0]
        self.csrf = json.loads(response["body"])["csrf"]
        return response

    def post(self, **extra):
        return self.call("/api/command", method="POST", payload={"operation": "web.list"},
                         headers={"HTTP_ORIGIN": "https://haven.example.ts.net", "HTTP_X_CSRF_TOKEN": self.csrf or "", **extra})

    def test_identity_and_host_are_required_before_static_or_api_access(self):
        for headers in ({"HTTP_TAILSCALE_USER_LOGIN": ""}, {"HTTP_TAILSCALE_USER_LOGIN": "other@example.com"}, {"HTTP_HOST": "attacker.example.com"}):
            for path in ("/", "/api/bootstrap"):
                self.assertEqual(self.call(path, headers=headers)["status"], "403 Forbidden")
        self.assertEqual(self.calls, [])

    def test_preview_has_owner_and_csrf_checks_and_never_reaches_writer(self):
        endpoint = {"socket": "/run/test-preview/request.sock", "service_uid": 1200}
        self.app.config["preview"] = endpoint
        self.app.preview_transport = Mock(return_value={"code": "ok", "data": {"status": "unsupported"}})
        self.bootstrap()
        request = {"protocol_version": 1, "operation": "web.preview", "request_id": "1" * 32,
                   "arguments": {"url": "https://shop.example.com/product"}}
        headers = {"HTTP_ORIGIN": "https://haven.example.ts.net", "HTTP_X_CSRF_TOKEN": self.csrf}
        for change in ({"HTTP_X_CSRF_TOKEN": "wrong"}, {"HTTP_TAILSCALE_USER_LOGIN": "other@example.com"}):
            response = self.call("/api/command", method="POST", payload=request, headers=headers | change)
            self.assertEqual(response["status"], "403 Forbidden")
        self.app.preview_transport.assert_not_called()
        response = self.call("/api/command", method="POST", payload=request, headers=headers)
        self.assertEqual(response["status"], "200 OK")
        self.app.preview_transport.assert_called_once_with(endpoint, request, timeout=10)
        self.assertEqual(self.calls, [])

    def test_photo_route_requires_session_and_rejects_non_image_payload(self):
        self.app.config["preview"] = {}
        self.app.preview_transport = Mock(return_value={"code": "ok", "data": {"mime": "text/html", "body": "PGgxPg=="}})
        photo = "/api/image/p/" + "f" * 32
        self.assertEqual(self.call(photo)["status"], "403 Forbidden")
        self.app.preview_transport.assert_not_called()
        self.bootstrap()
        self.assertEqual(self.call(photo, headers={"HTTP_TAILSCALE_USER_LOGIN": "other@example.com"})["status"], "403 Forbidden")
        self.assertEqual(self.call(photo)["status"], "404 Not Found")
        self.assertEqual(self.app.preview_transport.call_args.args[1]["arguments"], {"token": "f" * 32})
        self.assertEqual(self.calls, [])
        denied = self.call("/api/command", method="POST", payload={"operation": "web.preview_image"},
                           headers={"HTTP_ORIGIN": "https://haven.example.ts.net", "HTTP_X_CSRF_TOKEN": self.csrf})
        self.assertEqual(denied["status"], "403 Forbidden")

    def test_offer_search_binds_the_read_only_source_before_preview(self):
        self.bootstrap()
        endpoint = {"socket": "/run/test-preview/request.sock", "service_uid": 1200}
        self.app.config["preview"] = endpoint
        self.app.preview_transport = Mock(return_value={"code": "ok", "data": {"status": "ready", "offers": []}})
        source = {"url": "https://www.momenti.cz/synthetic/", "sku": "SYNTHETIC", "existing_shops": ["www.momenti.cz"]}
        self.app.transport = Mock(return_value={"code": "ok", "data": source | {"entry_version": 3}})
        request = {"protocol_version": 1, "request_id": "a" * 32, "operation": "web.find_offers",
                   "arguments": {"entry_id": "wi_" + "a" * 32}}
        headers = {"HTTP_ORIGIN": "https://haven.example.ts.net", "HTTP_X_CSRF_TOKEN": self.csrf}
        direct = request | {"operation": "web.offer_search_source"}
        injected = request | {"arguments": request["arguments"] | {"url": "https://elsewhere.example/"}}
        self.assertEqual(self.call("/api/command", method="POST", payload=direct, headers=headers)["status"], "403 Forbidden")
        self.assertEqual(self.call("/api/command", method="POST", payload=injected, headers=headers)["status"], "400 Bad Request")
        self.assertEqual(self.call("/api/command", method="POST", payload=request,
                                   headers=headers | {"HTTP_X_CSRF_TOKEN": "wrong"})["status"], "403 Forbidden")
        self.app.transport.assert_not_called()
        self.app.preview_transport.assert_not_called()
        result = self.call("/api/command", method="POST", payload=request, headers=headers)
        self.assertEqual(result["status"], "200 OK")
        self.assertEqual(json.loads(result["body"])["data"], {"status": "ready", "offers": [], "entry_version": 3,
                                                              "checked_at": "1970-01-01T02:46:40Z"})
        self.app.transport.assert_called_once_with(self.app.config, direct)
        self.app.preview_transport.assert_called_once_with(endpoint, request | {"arguments": source}, timeout=25)

    def test_background_search_uses_internal_admission_and_keeps_operations_out_of_http(self):
        self.bootstrap()
        endpoint = {"socket": "/run/test-preview/request.sock", "service_uid": 1200}
        self.app.config["preview"] = endpoint
        source = {"url": "https://www.momenti.cz/synthetic/", "sku": "SYNTHETIC", "existing_shops": ["www.momenti.cz"]}
        identity = {"entry_id": "wi_" + "a" * 32, "token": "b" * 32}
        result = {"status": "no_identity"}
        self.app.transport = Mock(side_effect=[{"code": "ok", "data": identity | {"source": source}}, {"code": "ok"}])
        self.app.preview_transport = Mock(return_value={"code": "ok", "data": result})
        headers = {"HTTP_ORIGIN": "https://haven.example.ts.net", "HTTP_X_CSRF_TOKEN": self.csrf}
        for operation in ("web.claim_offer_search", "web.finish_offer_search", "web.duplicate_offer"):
            self.assertEqual(self.call("/api/command", method="POST", payload={"operation": operation},
                                       headers=headers)["status"], "403 Forbidden")
        self.app.transport.assert_not_called()
        self.app.search_pending_offer()
        requests = [call.args[1] for call in self.app.transport.call_args_list]
        self.assertEqual([request["operation"] for request in requests], ["web.claim_offer_search", "web.finish_offer_search"])
        self.assertEqual(requests[1]["arguments"], identity | {"result": result})
        self.assertEqual(self.app.preview_transport.call_args.args[1]["arguments"], source)

    def test_verified_preview_can_suggest_an_existing_entry_without_exposing_gtin(self):
        self.bootstrap()
        self.app.config["preview"] = {"socket": "/run/test-preview/request.sock", "service_uid": 1200}
        barcode = "05711173337859"
        resolved = "https://www.fabini.cz/products/synthetic?variant=123"
        suggestion = {"entry_id": "wi_" + "a" * 32, "label": "Synthetic", "shop_host": "www.momenti.cz"}
        self.app.preview_transport = Mock(return_value={"code": "ok", "data": {
            "status": "ready", "variant_url": resolved, "gtin": barcode}})
        self.app.transport = Mock(return_value={"code": "ok", "data": {"entries": [suggestion]}})
        request = {"protocol_version": 1, "request_id": "a" * 32, "operation": "web.preview",
                   "arguments": {"url": "https://www.fabini.cz/products/synthetic"}}
        headers = {"HTTP_ORIGIN": "https://haven.example.ts.net", "HTTP_X_CSRF_TOKEN": self.csrf}
        response = self.call("/api/command", method="POST", payload=request, headers=headers)
        self.assertEqual(response["status"], "200 OK")
        self.assertEqual(json.loads(response["body"])["data"], {
            "status": "ready", "variant_url": resolved, "duplicates": [suggestion]})
        self.app.transport.assert_called_once_with(self.app.config, request | {
            "operation": "web.duplicate_offer", "arguments": {"url": resolved, "gtin": barcode}})

    def test_added_offer_takes_its_price_from_the_preview_worker_only(self):
        self.bootstrap()
        endpoint = {"socket": "/run/synthetic/preview.sock", "service_uid": 2002}
        stored = {"adapter": "momenti-microdata-v1", "result": {"status": "ok"}}
        self.app.config["preview"] = endpoint
        self.app.preview_transport = Mock(return_value={"code": "ok", "data": stored})
        url = "https://www.momenti.cz/synthetic/"
        base = {"protocol_version": 1, "operation": "web.add", "request_id": "e" * 32}

        def sent(**args):
            before = len(self.calls)
            response = self.call("/api/command", method="POST", payload=base | {"arguments": {"url": url, **args}},
                                 headers={"HTTP_ORIGIN": "https://haven.example.ts.net", "HTTP_X_CSRF_TOKEN": self.csrf})
            return response, [request["arguments"] for request in self.calls[before:]]

        self.assertEqual(sent(preview="f" * 32)[1], [{"url": url, "initial": stored}])
        call = self.app.preview_transport.call_args
        self.assertEqual((call.args[0], call.args[1]["operation"], call.args[1]["arguments"]),
                         (endpoint, "web.preview_result", {"token": "f" * 32, "url": url}))
        self.assertEqual(sent()[1], [{"url": url, "initial": None}])
        self.app.preview_transport.return_value = {"code": "ok", "data": {}}
        self.assertEqual(sent(preview="f" * 32)[1], [{"url": url, "initial": None}])
        self.app.preview_transport.side_effect = OSError
        self.assertEqual(sent(preview="f" * 32)[1], [{"url": url, "initial": None}])
        response, forwarded = sent(initial=stored)
        self.assertTrue(response["status"].startswith("400"))
        self.assertEqual(forwarded, [])

    def test_cookie_is_secure_scoped_and_httponly_and_csrf_requires_origin(self):
        response = self.bootstrap()
        cookie = response["headers"]["Set-Cookie"]
        for text in ("Secure", "HttpOnly", "SameSite=Strict", "Path=/wishlist/"):
            self.assertIn(text, cookie)
        self.assertIn(COOKIE, cookie)
        self.assertEqual(self.post(HTTP_ORIGIN="https://attacker.example.com")["status"], "403 Forbidden")
        self.assertEqual(self.post(HTTP_X_CSRF_TOKEN="x")["status"], "403 Forbidden")
        self.assertEqual(self.post(HTTP_SEC_FETCH_SITE="cross-site")["status"], "403 Forbidden")
        self.assertEqual(self.calls, [])
        self.assertEqual(self.post()["status"], "200 OK")
        self.assertEqual(len(self.calls), 1)

    def test_expired_or_forged_session_and_another_process_secret_are_rejected(self):
        self.bootstrap()
        original = self.cookie
        self.cookie = original[:-1] + ("a" if original[-1] != "a" else "b")
        self.assertEqual(self.post()["status"], "403 Forbidden")
        self.cookie = original
        self.now += 43201
        self.assertEqual(self.post()["status"], "403 Forbidden")

    def test_malformed_or_oversized_json_and_nonweb_roles_never_reach_domain(self):
        self.bootstrap()
        headers = {"HTTP_ORIGIN": "https://haven.example.ts.net", "HTTP_X_CSRF_TOKEN": self.csrf}
        for raw in (b'{"operation":"web.list","operation":"web.add"}', b'{"x":NaN}', b'{}' + b' ' * 16384):
            self.assertEqual(self.call("/api/command", method="POST", raw=raw, headers=headers)["status"], "400 Bad Request")
        self.assertEqual(self.call("/api/command", method="POST", payload={"operation": "collection.claim"}, headers=headers)["status"], "403 Forbidden")
        self.assertEqual(self.calls, [])

    def test_production_assets_never_offer_demo_or_checkout_and_keep_csp(self):
        response = self.call("/")
        self.assertIn(b'name="haven-mode" content="production"', response["body"])
        self.assertIn("connect-src 'self'", response["headers"]["Content-Security-Policy"])
        for path in ("/demo.mjs", "/../config.json", "/.git/config", "/scripts/"):
            self.assertEqual(self.call(path)["status"], "404 Not Found")

    def test_detail_link_serves_the_authenticated_shell_with_absolute_assets(self):
        path = "/items/wi_" + "a" * 32
        body = self.call(path)
        self.assertEqual(body["status"], "200 OK")
        self.assertIn(b'src="/wishlist/app.mjs"', body["body"])
        self.assertIn(b'href="/wishlist/styles.css"', body["body"])
        self.assertEqual(self.call(path + "/", method="HEAD")["body"], b"")
        self.assertEqual(self.call(path + "/api/command")["status"], "404 Not Found")
        self.assertEqual(self.call(path, headers={"HTTP_TAILSCALE_USER_LOGIN": ""})["status"], "403 Forbidden")

    def test_statistics_link_uses_the_same_owner_authenticated_shell(self):
        for path in ("/statistics", "/statistics/"):
            response = self.call(path)
            self.assertEqual(response["status"], "200 OK")
            self.assertIn(b'href="/wishlist/statistics"', response["body"])
            self.assertIn(b'src="/wishlist/app.mjs"', response["body"])
            self.assertEqual(self.call(path, headers={"HTTP_TAILSCALE_USER_LOGIN": ""})["status"], "403 Forbidden")
        self.assertEqual(self.call("/statistics/api/command")["status"], "404 Not Found")

    def test_owner_supplied_fonts_are_optional_same_origin_assets(self):
        self.assertEqual(self.call("/general-sans.woff2")["status"], "404 Not Found")
        with tempfile.TemporaryDirectory() as directory:
            assets = Path(directory) / "wishlist"
            shutil.copytree(ROOT, assets)
            fake = b"wOF2" + bytes(44)
            (assets / "general-sans.woff2").write_bytes(fake)
            with patch("scripts.wishlist_web_gateway.ROOT", assets):
                self.app = Application(self.app.config)
            self.assertIn(b'href="/wishlist/general-sans.woff2"', self.call("/")["body"])
            self.assertIn(b"@font-face", self.call("/styles.css")["body"])
            self.assertIn("font-src 'self'", self.call("/")["headers"]["Content-Security-Policy"])
            denied = self.call("/general-sans.woff2", headers={"HTTP_TAILSCALE_USER_LOGIN": ""})
            self.assertEqual(denied["status"], "403 Forbidden")
            response = self.call("/general-sans.woff2")
            self.assertEqual(response["headers"]["Content-Type"], "font/woff2")
            self.assertEqual(response["body"], fake)

    def test_domain_outage_returns_unknown_outcome_without_exposing_exception(self):
        self.bootstrap()
        def unavailable(*_):
            raise OSError("synthetic confidential path")
        self.app.transport = unavailable
        result = self.post()
        self.assertEqual(result["status"], "503 Service Unavailable")
        self.assertNotIn(b"confidential", result["body"])

    def test_statistics_use_the_same_owner_origin_and_csrf_boundary(self):
        self.bootstrap()
        payload = {"protocol_version": 1, "request_id": "a" * 32,
                   "operation": "web.statistics", "arguments": {"period": "month"}}
        headers = {"HTTP_ORIGIN": "https://haven.example.ts.net", "HTTP_X_CSRF_TOKEN": self.csrf}
        self.assertEqual(self.call("/api/command", method="POST", payload=payload, headers=headers)["status"], "200 OK")
        self.assertEqual(self.calls[-1], payload)
        for changed in ({"HTTP_ORIGIN": "https://attacker.example.com"}, {"HTTP_X_CSRF_TOKEN": "bad"},
                        {"HTTP_TAILSCALE_USER_LOGIN": "other@example.com"}):
            self.assertEqual(self.call("/api/command", method="POST", payload=payload, headers={**headers, **changed})["status"], "403 Forbidden")
        self.assertEqual(len(self.calls), 1)


    def test_root_unix_proxy_rewrites_host_and_only_exact_original_authority_is_admitted(self):
        self.app = proxy_headers_middleware(self.app, trusted_proxy="localhost", trusted_proxy_count=1,
            trusted_proxy_headers={"x-forwarded-host", "x-forwarded-proto"}, clear_untrusted=True)
        self.headers.update(HTTP_HOST="localhost", HTTP_X_FORWARDED_HOST="haven.example.ts.net", HTTP_X_FORWARDED_PROTO="https")
        self.assertEqual(self.call('/')["status"], "200 OK")
        self.bootstrap()
        self.assertEqual(self.post()["status"], "200 OK")
        self.assertEqual(self.call('/', headers={"HTTP_X_FORWARDED_HOST":"attacker.example.com"})["status"], "403 Forbidden")
        self.assertEqual(self.call('/', headers={"HTTP_X_FORWARDED_HOST":""})["status"], "403 Forbidden")
        self.assertEqual(self.call('/', headers={"HTTP_TAILSCALE_USER_LOGIN":""})["status"], "403 Forbidden")

    def test_production_assets_have_absolute_mount_paths_for_both_entry_urls(self):
        body=self.call('/')["body"]
        self.assertIn(b'href="/wishlist/styles.css"',body)
        self.assertIn(b'src="/wishlist/app.mjs"',body)
