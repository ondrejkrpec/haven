"""Read-only product preview. The worker has no wishlist database or account access."""

import argparse
import asyncio
from collections import OrderedDict
from contextlib import suppress
from decimal import Decimal
import re
import signal
import time

from scripts import wishlist_alza_history as alza_history
from scripts.wishlist_collection import ADAPTERS, VILGAIN_ADAPTER, validate_result
from scripts.wishlist_collector import fetch_process, request as socket_request
from scripts.wishlist_collector import run_fetch_process, run_image_process, vilgain_needs_browser, with_alza_stock
from scripts.wishlist_discovery import CATALOGS, KULINA, MAX_RESULTS, product_link
from scripts.wishlist_domain import source_host
from scripts.wishlist_extract import gtin_key
from scripts.wishlist_language_contract import PRODUCT_CATEGORIES, discovery_query
from scripts.wishlist_media import FABINI, ROBOROCK, DATART, FLAMARO, IMAGE_FRAME_LIMIT, image_url
from scripts.wishlist_money import cents, usual_price, valid_price
from scripts.wishlist_socket import PeerServer


RESULT_TTL = 900


class PreviewServer(PeerServer):
    def __init__(self, path, *, ingress_uid, fetcher=run_fetch_process, clock=time.monotonic, category_endpoint=None,
                 image_fetcher=run_image_process, alza_history_enabled=False, catalog_fetcher=fetch_process,
                 vilgain_browser=None, roborock_browser=None, fabini_browser=None, alza_stock_browser=None):
        super().__init__(path, ingress_uid=ingress_uid, deadline=25, max_connections=4, response_limit=IMAGE_FRAME_LIMIT)
        if vilgain_browser is not None:
            self.deadline = 36
        self.vilgain_browser = vilgain_browser
        self.alza_stock_browser = alza_stock_browser
        browsers = {ROBOROCK: roborock_browser, FABINI: fabini_browser}
        self.shopify_browsers = {shop: endpoint for shop, endpoint in browsers.items() if endpoint is not None}
        # Discovery visits shops concurrently but the isolated worker accepts one request at a time.
        self.shopify_lock = asyncio.Lock()
        self.adapters = {host: adapter for host, adapter in ADAPTERS.items() if host != alza_history.SHOP}
        if alza_history_enabled:
            self.adapters[alza_history.SHOP] = alza_history.ADAPTER
        self.fetcher = fetcher
        self.clock = clock
        self.active_hosts = set()
        self.next_attempt = {}
        self.category_endpoint = category_endpoint
        self.categories = OrderedDict()
        self.category_active = False
        self.preview_images = OrderedDict()
        self.preview_results = OrderedDict()
        self.image_cache = OrderedDict()
        self.image_fetcher = image_fetcher
        self.catalog_fetcher = catalog_fetcher
        self.discovery_active = False
        self.next_discovery = 0
        self.retry_until = {}
        self.image_locks = {}

    async def category_for(self, name):
        if self.category_endpoint is None:
            return None
        try:
            reply = await socket_request(self.category_endpoint, {"name": name}, timeout=14.5)
            value = reply.get("category")
            return value if value in PRODUCT_CATEGORIES else None
        except (OSError, ValueError, TimeoutError, EOFError):
            return None

    async def respond(self, request):
        if (set(request) != {"protocol_version", "operation", "arguments", "request_id"}
                or type(request["protocol_version"]) is not int or request["protocol_version"] != 1
                or not isinstance(request["arguments"], dict)
                or not isinstance(request["request_id"], str)
                or not re.fullmatch(r"[a-f0-9]{32}", request["request_id"])):
            raise ValueError("preview_request")
        request_id = request["request_id"]
        result = self.response(request_id, "ok")
        args = request["arguments"]
        if request["operation"] == "web.preview_category" and set(args) == {"token"}:
            return result | {"data": {"category": await self.category_proposal(args["token"])}}
        if request["operation"] == "web.preview_image":
            data = await self.preview_image(args)
            return result | {"data": data}
        if request["operation"] == "web.preview_result":
            return result | {"data": self.preview_result(args)}
        if request["operation"] == "web.find_offers":
            return result | {"data": await self.find_offers(args)}
        if (request["operation"] != "web.preview" or set(args) != {"url"}
                or not isinstance(args["url"], str) or not 1 <= len(args["url"]) <= 4096):
            raise ValueError("preview_arguments")
        url = args["url"]
        host = source_host(url)
        adapter = self.adapters.get(host)
        if adapter is None:
            return result | {"data": {"status": "unsupported"}}
        if not self.reserve_host(host):
            return result | {"data": {"status": "retry_later"}}
        try:
            if host in self.shopify_browsers:
                outcome = await self.read_shopify(host, url)
            else:
                identity = {"identify": True} if host in CATALOGS else {}
                outcome = await self.fetcher({"url": url, "adapter": adapter}, timeout=8, preview=True, **identity)
            if self.vilgain_browser is not None and adapter == VILGAIN_ADAPTER and vilgain_needs_browser(outcome):
                try:
                    candidate = await socket_request(self.vilgain_browser, {"protocol_version": 1,
                        "operation": "browser.preview", "url": url}, timeout=27)
                    validate_result({key: value for key, value in candidate.items() if key != "variant_url"}, shop=host)
                    outcome = candidate
                except (OSError, EOFError, ValueError, TimeoutError):
                    pass
            if adapter == alza_history.ADAPTER:
                outcome = await with_alza_stock(self.alza_stock_browser, url, outcome)
            delay = self.defer_host(host, outcome)
        finally:
            self.active_hosts.remove(host)
        if delay == 0 and host == "www.intimissimi.com" and (variants := outcome.get("variants")):
            return result | {"data": {"status": "choose_variant", "variants": variants}}
        if outcome["status"] != "ok":
            return result | {"data": {"status": "retry_later" if delay else "unavailable"}}
        offer = outcome["offer"]
        if offer["price"] is not None and not valid_price(offer["price"], offer.get("currency")):
            return result | {"data": {"status": "unavailable"}}
        data = {"status": "ready", "name": offer["name"], "price": offer["price"], "availability": offer["availability"]}
        if len(self.preview_results) >= 64:
            self.preview_results.popitem(last=False)
        self.preview_results[request_id] = (self.clock() + RESULT_TTL, outcome.get("variant_url", url), {
            "adapter": adapter, "result": {key: value for key, value in outcome.items() if key != "variant_url"}})
        data["result_token"] = request_id
        if "original_price" in outcome:
            data["original_price"] = outcome["original_price"]
        if history := outcome.get("history"):
            data |= {"usual_price_cents": usual_price([cents(price) for _, price in history]), "usual_days": len(history)}
        if barcode := gtin_key(outcome.get("gtin")):
            data["gtin"] = barcode
        if "variant_url" in outcome:
            data["variant_url"] = outcome["variant_url"]
        if picture := image_url(host, outcome.get("image_url")):
            if len(self.preview_images) >= 64:
                self.preview_images.popitem(last=False)
            self.preview_images[request_id] = (self.clock() + 600, host, picture)
            data["image"] = "/wishlist/api/image/p/" + request_id
        if self.category_endpoint is not None:
            if len(self.categories) >= 64:
                self.categories.popitem(last=False)
            self.categories[request_id] = (self.clock() + 45, offer["name"])
            data["category_token"] = request_id
        return result | {"data": data}

    def preview_result(self, args):
        """Return a recent verified result once more, bound to the exact link shown in the preview."""
        if set(args) != {"token", "url"} or not isinstance(args["token"], str) or not re.fullmatch(r"[a-f0-9]{32}", args["token"]):
            raise ValueError("result_arguments")
        saved = self.preview_results.get(args["token"])
        if saved is None or self.clock() >= saved[0] or args["url"] != saved[1]:
            return {}
        return saved[2]

    def defer_host(self, host, outcome):
        delay = outcome["retry_after"]
        if outcome["http_status"] == 429:
            delay = max(delay, 86400)
        if delay:
            self.retry_until[host] = max(self.retry_until.get(host, 0), self.clock() + delay)
        return delay

    def reserve_host(self, host):
        now = self.clock()
        if host in self.active_hosts or now < max(self.next_attempt.get(host, 0), self.retry_until.get(host, 0)):
            return False
        self.active_hosts.add(host)
        self.next_attempt[host] = now + 2
        return True

    async def read_shopify(self, host, url):
        from scripts.wishlist_fetch import failure

        if not product_link(host, url):
            return failure("destination_denied")
        try:
            request = {"protocol_version": 1, "operation": "browser.preview", "url": url}
            async with self.shopify_lock:
                result = await socket_request(self.shopify_browsers[host], request, timeout=10)
            validate_result({key: value for key, value in result.items() if key != "variant_url"}, shop=host)
            return result
        except (OSError, EOFError, ValueError, TimeoutError):
            return failure("network_failed")

    async def identify(self, host, url):
        if host in self.shopify_browsers:
            result = await self.read_shopify(host, url)
        else:
            result = await self.fetcher({"url": url, "adapter": self.adapters[host]},
                                        timeout=7 if host in (FLAMARO, KULINA) else 4.5,
                                        preview=True, identify=True)
        self.defer_host(host, result)
        return result

    async def query_for(self, name):
        if self.category_endpoint is None:
            return None
        try:
            reply = await socket_request(self.category_endpoint, {"product_name": name}, timeout=8)
            return discovery_query(name, reply.get("query"))
        except (OSError, ValueError, TimeoutError, EOFError):
            return None

    async def search_catalog(self, host, query):
        if host in self.shopify_browsers:
            request = {"protocol_version": 1, "operation": "browser.catalog", "shop": host, "query": query}
            async with self.shopify_lock:
                result = await socket_request(self.shopify_browsers[host], request, timeout=7)
            if set(result) != {"http_status", "retry_after", "urls"}:
                return None
        else:
            result = await self.catalog_fetcher({"shop": host, "query": query}, timeout=7 if host == KULINA else 4, mode="--catalog")
        self.defer_host(host, result)
        return result.get("urls")

    async def find_in_shop(self, host, barcode, query):
        if not self.reserve_host(host):
            return False, None
        try:
            async with asyncio.timeout(16):
                urls = await self.search_catalog(host, barcode)
                if host == DATART and urls == []:
                    # The catalog indexes barcodes with the merchant's original padding.
                    if len(barcode) == 12:
                        urls = await self.search_catalog(host, "0" + barcode)
                    for width in (13, 12):
                        if urls == [] and len(barcode) > width and not barcode[:-width].strip("0"):
                            urls = await self.search_catalog(host, barcode[-width:])
                if host != KULINA and urls == [] and (words := await query()) and words != barcode:
                    urls = await self.search_catalog(host, words)
                if urls is None:
                    return False, None
                checked = True
                for url in urls[:MAX_RESULTS]:
                    if self.clock() < self.retry_until.get(host, 0):
                        return False, None
                    url = product_link(host, url)
                    if url is None:
                        checked = False
                        continue
                    outcome = await self.identify(host, url)
                    if outcome["status"] != "ok":
                        checked = False
                        continue
                    if not outcome.get("gtin") and self.clock() < self.retry_until.get(host, 0):
                        return False, None
                    if gtin_key(outcome.get("gtin")) != gtin_key(barcode):
                        continue
                    link = product_link(host, outcome.get("variant_url", url))
                    if link:
                        offer = outcome["offer"]
                        if offer["price"] is not None and not valid_price(offer["price"], offer.get("currency")):
                            return False, None
                        return True, {"url": link, "name": offer["name"], "price": offer["price"],
                                      "availability": offer["availability"]}
                return checked, None
        except (TimeoutError, EOFError, KeyError, TypeError, ValueError, OSError):
            return False, None
        finally:
            self.active_hosts.remove(host)

    async def find_offers(self, args):
        if (set(args) != {"url", "existing_shops", "sku"} or not isinstance(args["existing_shops"], list)
                or (args["sku"] is not None and (not isinstance(args["sku"], str) or not 1 <= len(args["sku"]) <= 100))
                or len(args["existing_shops"]) > 12 or any(not isinstance(shop, str) for shop in args["existing_shops"])):
            raise ValueError("discovery_arguments")
        url = args["url"]
        host = source_host(url)
        if host not in CATALOGS:
            return {"status": "unsupported"}
        shops = sorted(CATALOGS - set(args["existing_shops"]) - {host})
        if not shops:
            return {"status": "no_shops"}
        now = self.clock()
        if self.discovery_active or now < self.next_discovery or not self.reserve_host(host):
            return {"status": "retry_later"}
        self.discovery_active = True
        self.next_discovery = now + 20
        try:
            try:
                origin = await self.identify(host, url)
            finally:
                self.active_hosts.remove(host)
            if origin["status"] != "ok":
                return {"status": "unavailable"}
            if args["sku"] is not None and origin["offer"]["sku"] != args["sku"]:
                return {"status": "source_changed"}
            barcode = origin.get("gtin")
            if not gtin_key(barcode):
                return {"status": "retry_later" if self.clock() < self.retry_until.get(host, 0) else "no_identity"}
            query_task = None

            async def fallback_query():
                nonlocal query_task
                if query_task is None:
                    query_task = asyncio.create_task(self.query_for(origin["offer"]["name"]))
                return await asyncio.shield(query_task)

            try:
                results = await asyncio.gather(*(self.find_in_shop(shop, barcode, fallback_query) for shop in shops))
            finally:
                if query_task is not None:
                    query_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await query_task
            offers = [offer for _, offer in results if offer is not None]
            offers.sort(key=lambda offer: (offer["price"] is None, Decimal(offer["price"] or 0), offer["url"]))
            checked = sum(success for success, _ in results)
            return {"status": "ready" if checked else "unavailable", "offers": offers,
                    "checked_shops": checked, "total_shops": len(shops)}
        finally:
            self.discovery_active = False

    async def category_proposal(self, token):
        if not isinstance(token, str) or not re.fullmatch(r"[a-f0-9]{32}", token):
            raise ValueError("category_token")
        saved = self.categories.pop(token, None)
        if saved is None or self.category_active or self.clock() >= saved[0]:
            return None
        self.category_active = True
        try:
            category = await self.category_for(saved[1])
            return category if category != "uncategorized" else None
        finally:
            self.category_active = False


    async def preview_image(self, args):
        if set(args) == {"token"}:
            token = args["token"]
            if not isinstance(token, str) or not re.fullmatch(r"[a-f0-9]{32}", token):
                raise ValueError("image_token")
            registered = self.preview_images.get(token)
            if not registered or registered[0] <= self.clock():
                return {}
            _, shop, url = registered
        elif set(args) == {"shop", "url"} and isinstance(args["shop"], str):
            shop, url = args["shop"], args["url"]
        else:
            raise ValueError("image_arguments")
        if not image_url(shop, url):
            return {}
        key = (shop, url)
        # Share short-lived results, including failures, across tabs and detail views.
        lock, users = self.image_locks.get(key, (asyncio.Lock(), 0))
        self.image_locks[key] = lock, users + 1
        try:
            async with lock:
                now = self.clock()
                cached = self.image_cache.get(key)
                if cached and cached[0] > now:
                    self.image_cache.move_to_end(key)
                    return cached[1]
                host = source_host(url)
                if now < self.retry_until.get(host, 0):
                    return {}
                data = await self.image_fetcher({"shop": shop, "url": url}, timeout=3)
                delay = data.get("retry_after")
                if type(delay) is int and 0 < delay <= 31536000:
                    self.retry_until[host] = max(self.retry_until.get(host, 0), self.clock() + delay)
                image = {key: data[key] for key in ("mime", "body")} if {"mime", "body"} <= data.keys() else {}
                if key not in self.image_cache and len(self.image_cache) >= 32:
                    self.image_cache.popitem(last=False)
                self.image_cache[key] = (self.clock() + (1800 if image else 120), image)
                self.image_cache.move_to_end(key)
                return image
        finally:
            _, users = self.image_locks[key]
            if users == 1:
                del self.image_locks[key]
            else:
                self.image_locks[key] = lock, users - 1


async def serve(path, ingress_uid, language_uid, *, alza_history_enabled=False, vilgain_browser_uid=None,
                roborock_browser_uid=None, fabini_browser_uid=None, alza_stock_browser_uid=None):
    stopped = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stopped.set)
    category_endpoint = None if language_uid is None else {
        "socket": "/run/haven-wishlist-language/category/request.sock", "service_uid": language_uid,
    }
    def browser_endpoint(uid):
        return None if uid is None else {"socket": "/run/haven-wishlist-browser/request.sock", "service_uid": uid}

    server = PreviewServer(path, ingress_uid=ingress_uid, category_endpoint=category_endpoint,
                           alza_history_enabled=alza_history_enabled, vilgain_browser=browser_endpoint(vilgain_browser_uid),
                           roborock_browser=browser_endpoint(roborock_browser_uid),
                           fabini_browser=browser_endpoint(fabini_browser_uid),
                           alza_stock_browser=browser_endpoint(alza_stock_browser_uid))
    await server.start()
    try:
        await stopped.wait()
    finally:
        await server.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", required=True)
    parser.add_argument("--client-uid", required=True, type=int)
    parser.add_argument("--language-uid", type=int)
    parser.add_argument("--alza-history", action="store_true")
    parser.add_argument("--vilgain-browser-uid", type=int)
    parser.add_argument("--roborock-browser-uid", type=int)
    parser.add_argument("--fabini-browser-uid", type=int)
    parser.add_argument("--alza-stock-browser-uid", type=int)
    args = parser.parse_args()
    asyncio.run(serve(args.socket, args.client_uid, args.language_uid, alza_history_enabled=args.alza_history,
                      vilgain_browser_uid=args.vilgain_browser_uid, roborock_browser_uid=args.roborock_browser_uid,
                      fabini_browser_uid=args.fabini_browser_uid, alza_stock_browser_uid=args.alza_stock_browser_uid))


if __name__ == "__main__":
    main()
