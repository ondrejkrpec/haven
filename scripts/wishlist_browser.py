"""Fresh sandboxed Chromium with peer-authenticated bounded egress."""

import argparse
import asyncio
from contextlib import AsyncExitStack
import hashlib
import json
import os
from pathlib import Path
import secrets
import signal
import sys
import tempfile
import time
from urllib.parse import urlsplit

from scripts.wishlist_alza import public_offer
from scripts.wishlist_collection import ADAPTERS, FABINI_ADAPTER, JOB_KEYS, ROBOROCK_ADAPTER, VILGAIN_ADAPTER, validate_result
from scripts.wishlist_discovery import MAX_BYTES as MAX_CATALOG_BYTES, MAX_RESULTS, SHOPIFY, links, product_link, shopify_search_path
from scripts.wishlist_egress import ALZA_HOSTS, VILGAIN_HOSTS, VILGAIN_VERIFICATION_HOST, tunnel
from scripts.wishlist_extract import MAX_BYTES, extract, identity
from scripts.wishlist_fetch import failure, offer_result, retry_delay
from scripts.wishlist_media import FABINI, ROBOROCK
from scripts.wishlist_protocol import MAX_FRAME, close_writer, decode, peer_uid
from scripts.wishlist_process import clean_managed_group, descendants, kill_snapshot, managed_group, process_start
from scripts.wishlist_socket import PeerServer, socket_path
from scripts import wishlist_alza_history as alza_history, wishlist_vilgain

WORKER_DEADLINE = 65


def validate_admission(request):
    if (not isinstance(request, dict)
            or type(request.get("protocol_version")) is not int or request["protocol_version"] != 1):
        raise ValueError("browser_request")
    operation = request.get("operation")
    if operation == "browser.catalog" and set(request) == {"protocol_version", "operation", "shop", "query"}:
        shopify_search_path(request["query"])
        if not isinstance(request["shop"], str) or request["shop"] not in SHOPIFY:
            raise ValueError("browser_destination")
        return request["shop"]
    url = request.get("url")
    if not isinstance(url, str) or not 1 <= len(url) <= 4096:
        raise ValueError("browser_request")
    keys = {"protocol_version", "operation", "url"}
    if operation == alza_history.STOCK_OPERATION and set(request) == keys:
        shop = alza_history.SHOP
        alza_history.product(url)
    elif operation == "browser.preview" and set(request) == keys:
        shop = urlsplit(url).hostname
        if shop != wishlist_vilgain.SHOP and shop not in SHOPIFY:
            raise ValueError("browser_destination")
    elif operation == "browser.fetch" and set(request) == keys | {"job"}:
        job = request["job"]
        if (not isinstance(job, dict) or set(job) != JOB_KEYS
                or hashlib.sha256(url.encode()).hexdigest() != job["url_sha256"]):
            raise ValueError("browser_request")
        shop = {"alza-public-price-v1": "www.alza.cz", VILGAIN_ADAPTER: wishlist_vilgain.SHOP,
                ROBOROCK_ADAPTER: ROBOROCK, FABINI_ADAPTER: FABINI}.get(job["adapter"])
    else:
        raise ValueError("browser_request")
    parsed = urlsplit(url)
    if (shop is None or parsed.scheme != "https" or parsed.hostname != shop or parsed.port not in (None, 443)
            or parsed.username is not None or parsed.password is not None or parsed.fragment
            or "\\" in url or any(ord(c) <= 32 or ord(c) == 127 for c in url)):
        raise ValueError("browser_destination")
    if shop == wishlist_vilgain.SHOP:
        wishlist_vilgain.product_path(url)
    elif shop in SHOPIFY:
        canonical = product_link(shop, url)
        if canonical is None or identity(canonical) != identity(url):
            raise ValueError("browser_destination")
    else:
        identity(url)
    return shop


def browser_failure(request, reason, *, retry_after=0):
    if request["operation"] == alza_history.STOCK_OPERATION:
        return {"availability": "unknown", "http_status": None, "retry_after": retry_after}
    if request["operation"] == "browser.catalog":
        return {"http_status": None, "retry_after": retry_after, "urls": None}
    return failure(reason, retry_after=retry_after)


def validate_browser_result(result, request):
    if request["operation"] == alza_history.STOCK_OPERATION:
        alza_history.validate_stock(result)
        return
    if request["operation"] == "browser.catalog":
        urls = result.get("urls")
        if (set(result) != {"http_status", "retry_after", "urls"}
                or (result["http_status"] is not None and (type(result["http_status"]) is not int
                                                           or not 100 <= result["http_status"] <= 599))
                or type(result["retry_after"]) is not int or not 0 <= result["retry_after"] <= 31536000
                or (urls is not None and (result["http_status"] != 200 or not isinstance(urls, list)
                                          or len(urls) > MAX_RESULTS
                                          or any(not product_link(request["shop"], url) for url in urls)))):
            raise ValueError("browser_catalog")
        return
    preview = request["operation"] == "browser.preview"
    validate_result({key: value for key, value in result.items() if not (preview and key == "variant_url")},
                    shop=urlsplit(request["url"]).hostname)
    if preview and "variant_url" in result:
        if urlsplit(request["url"]).hostname in SHOPIFY:
            host, path, query = identity(request["url"])
            variant = product_link(host, result["variant_url"])
            if (result["status"] != "ok" or query or variant is None
                    or identity(variant)[:2] != (host, path) or not identity(variant)[2]):
                raise ValueError("browser_variant")
            return
        base, sku = wishlist_vilgain.product_path(request["url"])
        if (result["status"] != "ok" or sku is not None or wishlist_vilgain.product_path(result["variant_url"])
                != (base, result["offer"]["sku"])):
            raise ValueError("browser_variant")


def load_config(path):
    with path.open("rb") as stream:
        config = decode(stream.read(MAX_FRAME + 1))
    uid_keys = {"socket_gid", "client_uid", "egress_uid"}
    keys = {"socket", "egress_socket", "python", "chromium", "xvfb", "xauth"} | uid_keys
    if (not keys <= set(config) or set(config) - keys - {"preview_uid"}
            or any(type(config[key]) is not int or not 1 <= config[key] < 2**31
                   for key in config.keys() & (uid_keys | {"preview_uid"}))):
        raise ValueError("browser_config")
    for key in ("socket", "egress_socket"):
        socket_path(config[key])
    for key in ("python", "chromium", "xvfb", "xauth"):
        value = Path(config[key])
        if not value.is_absolute() or value.parent.resolve() != value.parent or not os.access(value, os.X_OK):
            raise ValueError("browser_executable")
    return config


async def bridge(config, reader, writer):
    remote = None
    try:
        async with asyncio.timeout(70):
            other, remote = await asyncio.open_unix_connection(config["egress_socket"])
            if peer_uid(remote.get_extra_info("socket")) != config["egress_uid"]:
                raise ValueError("browser_egress_identity")
            await tunnel(reader, writer, other, remote)
    except (OSError, ValueError, TimeoutError):
        pass
    finally:
        if remote is not None:
            await close_writer(remote)
        await close_writer(writer)


async def render(config, admission):
    from playwright.async_api import async_playwright
    shop = validate_admission(admission)
    vilgain = shop == wishlist_vilgain.SHOP
    preview = admission["operation"] == "browser.preview"
    catalog = admission["operation"] == "browser.catalog"
    shopify = shop in SHOPIFY
    alza_stock = admission["operation"] == alza_history.STOCK_OPERATION
    hosts = {shop} if shopify else VILGAIN_HOSTS if vilgain else ALZA_HOSTS
    url = f"https://{shop}" + shopify_search_path(admission["query"]) if catalog else admission["url"]
    if alza_stock:
        _, url = alza_history.product(url)
    if shopify and not catalog:
        url = product_link(shop, url)
    tasks = set()

    def connected(reader, writer):
        if len(tasks) >= 16:
            writer.close()
            return
        task = asyncio.create_task(bridge(config, reader, writer))
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    proxy = await asyncio.start_server(connected, "127.0.0.1", 0)
    display_process = None
    display_reader = None
    try:
        async with asyncio.timeout(12 if shopify or alza_stock else 25 if preview else 60), AsyncExitStack() as stack:
            temporary = stack.enter_context(tempfile.TemporaryDirectory(prefix="haven-browser-"))
            root = Path(temporary)
            for name in ("home", "cache", "tmp"):
                (root / name).mkdir(mode=0o700)
            auth = root / "Xauthority"
            auth.touch(mode=0o600)
            cookie = secrets.token_hex(16)

            async def authorize(display):
                process = await asyncio.create_subprocess_exec(config["xauth"], "-f", str(auth), "add", display,
                    "MIT-MAGIC-COOKIE-1", cookie, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
                if await process.wait() != 0:
                    raise ValueError("browser_display_auth")

            await authorize(":0")
            read_fd, write_fd = os.pipe()
            try:
                display_process = await asyncio.create_subprocess_exec(config["xvfb"], "-displayfd", str(write_fd),
                    "-screen", "0", "1280x960x24", "-nolisten", "tcp", "-auth", str(auth), "-noreset",
                    pass_fds=(write_fd,), stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
                display_reader = os.fdopen(read_fd, "rb", buffering=0)
            finally:
                os.close(write_fd)
            # The display pipe is read through asyncio so startup can be cancelled/reaped.
            display_stream = asyncio.StreamReader()
            transport, _ = await asyncio.get_running_loop().connect_read_pipe(
                lambda: asyncio.StreamReaderProtocol(display_stream), display_reader)
            try:
                async with asyncio.timeout(5):
                    number = (await display_stream.readline()).decode().strip()
            finally:
                transport.close()
                display_reader = None
            if not number.isdecimal() or len(number) > 5:
                raise ValueError("browser_display")
            display = ":" + number
            await authorize(display)
            browser_env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": str(root / "home"),
                           "TMPDIR": str(root / "tmp"), "XDG_CACHE_HOME": str(root / "cache"),
                           "DISPLAY": display, "XAUTHORITY": str(auth)}
            async with async_playwright() as pw:
                browser = await pw.chromium.launch(headless=False, chromium_sandbox=True, timeout=15000,
                    executable_path=config["chromium"], env=browser_env,
                    proxy={"server": "http://127.0.0.1:" + str(proxy.sockets[0].getsockname()[1]), "bypass": "<-loopback>"})
                try:
                    context = await browser.new_context(accept_downloads=False, service_workers="block",
                                                        java_script_enabled=not shopify)
                    async def block_websocket(route):
                        await route.close()
                    await context.route_web_socket("**/*", block_websocket)
                    page = await context.new_page()
                    target = identity(url)

                    async def route_request(route):
                        request = route.request
                        parsed = urlsplit(request.url)
                        allowed = (parsed.scheme == "https" and parsed.hostname in hosts and parsed.port in (None, 443)
                            and parsed.username is None and parsed.password is None)
                        if request.is_navigation_request() and request.frame == page.main_frame:
                            allowed = allowed and request.method == "GET" and identity(request.url) == target
                        elif shopify:
                            allowed = False
                        elif parsed.hostname == VILGAIN_VERIFICATION_HOST:
                            allowed = allowed and request.method in ("GET", "HEAD", "POST") and request.resource_type in (
                                "script", "fetch", "xhr")
                        else:
                            allowed = allowed and request.method in ("GET", "HEAD")
                        if allowed:
                            await route.continue_()
                        else:
                            await route.abort()

                    await context.route("**/*", route_request)
                    if shopify:
                        return await read_shopify(page, shop, url, preview=preview, catalog=catalog)
                    if vilgain:
                        return await render_vilgain(page, url, preview=preview)
                    if alza_stock:
                        return await read_alza_stock(page, url)
                    response = await page.goto(url, wait_until="domcontentloaded", timeout=30000)
                    status = response.status if response is not None else None
                    if status in (401, 403, 429):
                        return failure("source_http_" + str(status), status="blocked", http_status=status)
                    if status != 200:
                        return failure("source_http_error", http_status=status)
                    if identity(page.url) != target:
                        return failure("redirect_denied", http_status=status)
                    await page.locator('[data-testid="price-primary"]').wait_for(timeout=8000)
                    html = await page.content()
                    if len(html.encode()) > MAX_BYTES:
                        return failure("document_limit", http_status=200)
                    offer = public_offer(html, url)
                    return {"status": "ok", "reason": "structured_offer_candidate", "http_status": 200,
                            "retry_after": 0, "offer": offer}
                finally:
                    await browser.close()
    finally:
        proxy.close()
        await proxy.wait_closed()
        for task in tuple(tasks):
            task.cancel()
        await asyncio.gather(*tuple(tasks), return_exceptions=True)
        if display_reader is not None:
            display_reader.close()
        if display_process is not None and display_process.returncode is None:
            display_process.terminate()
            try:
                await asyncio.wait_for(display_process.wait(), 3)
            except TimeoutError:
                display_process.kill()
                await display_process.wait()


async def read_alza_stock(page, url):
    response = await page.goto(url, wait_until="domcontentloaded", timeout=6500)
    status = response.status if response is not None else None
    delay = retry_delay(response.headers.get("retry-after")) if response is not None else 0
    availability = "unknown"
    if status == 200 and identity(page.url) == identity(url):
        label = page.locator('[data-testid*="availability-availabilityText"]:visible:text-matches("[^ ]")')
        await label.wait_for(timeout=3000)
        labels = await label.all_inner_texts()
        if identity(page.url) == identity(url):
            availability = alza_history.visible_stock(labels)
    return {"http_status": status, "retry_after": delay, "availability": availability}


async def read_shopify(page, shop, url, *, preview, catalog):
    response = await page.goto(url, wait_until="commit", timeout=8000)
    status = response.status if response is not None else None
    headers = response.headers if response is not None else {}
    retry = retry_delay(headers.get("retry-after"))
    same_document = response is not None and identity(response.url) == identity(url)
    media = headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if catalog:
        result = {"http_status": status, "retry_after": retry, "urls": None}
        if same_document and status == 200 and not retry and media == "application/json":
            body = await response.body()
            if len(body) <= MAX_CATALOG_BYTES:
                result["urls"] = links(shop, body, "")
        return result
    if response is not None and not same_document:
        return failure("redirect_denied")
    if status in (401, 403, 429):
        return failure("source_http_" + str(status), status="blocked", http_status=status, retry_after=retry)
    if status != 200 or retry:
        return failure("source_http_error", http_status=status, retry_after=retry)
    if media not in ("text/html", "application/xhtml+xml"):
        return failure("unsupported_content_type", http_status=status)
    body = await response.body()
    if len(body) > MAX_BYTES:
        return failure("document_limit", http_status=status)
    candidate = extract(body, url, resolve_fabini_variant=shop == FABINI, identify=True)
    return offer_result(candidate, ADAPTERS[shop], shop, preview=preview, identify=True)


async def render_vilgain(page, url, *, preview):
    from playwright.async_api import TimeoutError as BrowserTimeout

    next_document = asyncio.get_running_loop().create_future()

    def observe(response):
        if (response.status != 202 and not next_document.done() and response.request.is_navigation_request()
                and response.request.frame == page.main_frame and identity(response.url) == identity(url)):
            next_document.set_result(response)

    page.on("response", observe)
    try:
        response = await page.goto(url, wait_until="commit", timeout=12000)
        if response is None or identity(response.url) != identity(url):
            return failure("redirect_denied")
        retry = retry_delay(response.headers.get("retry-after"))
        if response.status == 202 and response.headers.get("x-amzn-waf-action") == "challenge" and not retry:
            try:
                # The stock browser executes the interstitial and reloads the same public page.
                response = await asyncio.wait_for(next_document, 13)
            except TimeoutError:
                return failure("source_http_error", http_status=202)
            retry = retry_delay(response.headers.get("retry-after"))
        if response.status in (401, 403, 429):
            return failure("source_http_" + str(response.status), status="blocked", http_status=response.status,
                           retry_after=retry)
        if response.status != 200:
            return failure("source_http_error", http_status=response.status, retry_after=retry)
        body = await response.body()
        if len(body) > MAX_BYTES:
            return failure("document_limit", http_status=200)
        return offer_result(wishlist_vilgain.public_offer(body, url), VILGAIN_ADAPTER, wishlist_vilgain.SHOP,
                            preview=preview, retry_after=retry)
    except BrowserTimeout:
        return failure("fetch_timeout")
    finally:
        page.remove_listener("response", observe)


class BrowserServer(PeerServer):
    def __init__(self, config, config_path):
        super().__init__(config["socket"], ingress_uid=config["client_uid"], socket_gid=config["socket_gid"], max_connections=2)
        self.config, self.config_path = config, config_path
        self.deadline = 75  # Fixed browser-only budget; normal W2/W5 deadlines remain unchanged.
        self.busy = False
        self.retry_until = {}

    def allows_peer(self, uid):
        return super().allows_peer(uid) or uid == self.config.get("preview_uid")

    async def respond_to_peer(self, request, uid):
        operations = {"browser.fetch"} if uid == self.ingress_uid else {"browser.preview", "browser.catalog"}
        if not isinstance(request, dict) or request.get("operation") not in operations | {alza_history.STOCK_OPERATION}:
            return self.response(None, "denied")
        return await self.respond(request)

    async def respond(self, request):
        shop = validate_admission(request)
        if (remaining := self.retry_until.get(shop, 0) - time.monotonic()) > 0:
            retry = int(remaining) + 1
            return browser_failure(request, "source_http_error", retry_after=retry)
        if self.busy:
            return browser_failure(request, "network_failed")
        self.busy = True
        process = None
        start = None
        workspace = None
        try:
            workspace = tempfile.TemporaryDirectory(prefix="haven-browser-job-")
            environment = {"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1", "TMPDIR": workspace.name}
            if "PYTHONPATH" in os.environ:
                environment["PYTHONPATH"] = os.environ["PYTHONPATH"]
            process = await asyncio.create_subprocess_exec(self.config["python"], "-B", "-m", "scripts.wishlist_browser",
                "worker", "--config", str(self.config_path), env=environment,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, start_new_session=True)
            try:
                start = process_start(Path("/proc") / str(process.pid) / "stat")[1]
            except OSError:
                pass
            async with asyncio.timeout(WORKER_DEADLINE):
                output, _ = await process.communicate(json.dumps(request).encode())
            if process.returncode != 0:
                return browser_failure(request, "network_failed")
            result = decode(output)
            validate_browser_result(result, request)
            stock = request["operation"] == alza_history.STOCK_OPERATION
            if (shop in SHOPIFY or stock) and (
                    delay := result["retry_after"] or ((86400 if stock else 60) if result["http_status"] == 429 else 0)):
                self.retry_until[shop] = time.monotonic() + delay
            return result
        except TimeoutError:
            return browser_failure(request, "fetch_timeout")
        finally:
            if process is not None:
                if process.returncode is None:
                    if start is not None:
                        kill_snapshot(descendants(process.pid, expected_start=start))
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    await process.communicate()
                clean_managed_group()
            try:
                if workspace is not None:
                    workspace.cleanup()
            finally:
                self.busy = False


async def serve(config, path):
    server = BrowserServer(config, path)
    stopped = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stopped.set)
    try:
        await server.start()
        print('{"service":"wishlist-browser","result":"ready"}', flush=True)
        await stopped.wait()
    finally:
        await server.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("serve", "worker"))
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        config = load_config(args.config)
        if args.mode == "serve":
            roles = [os.geteuid(), config["client_uid"], config["egress_uid"]]
            if "preview_uid" in config:
                roles.append(config["preview_uid"])
            if not managed_group() or len(set(roles)) != len(roles):
                raise ValueError("browser_managed_cgroup_required")
            asyncio.run(serve(config, args.config))
        else:
            admission = decode(sys.stdin.buffer.read(MAX_FRAME + 1))
            try:
                result = asyncio.run(render(config, admission))
                validate_browser_result(result, admission)
            except TimeoutError:
                result = browser_failure(admission, "fetch_timeout")
            except Exception:
                result = browser_failure(admission, "offer_unverified")
            print(json.dumps(result))
    except Exception:
        return 78
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
