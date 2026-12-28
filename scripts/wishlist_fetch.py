"""W3 no-model HTTPS worker. Run in a killable process with a whole-job deadline."""

import base64
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
import hashlib
import http.client
import ipaddress
import io
import json
from pathlib import Path
import re
import socket
import ssl
import subprocess
import sys
import tempfile
from urllib.parse import unquote, urlencode, urljoin, urlsplit

from scripts import wishlist_alza_history as alza_history
from scripts.wishlist_collection import (
    ADAPTERS, DATART_ADAPTER, DELONGHI_ADAPTER, FLAMARO_ADAPTER, HOMEWARE_ADAPTER, KULINA_ADAPTER, MAGNUM_ADAPTER,
    MIRONET_ADAPTER, POTTEN_ADAPTER, SHOPIFY_ADAPTER, VILGAIN_ADAPTER, validate_result,
)
from scripts.wishlist_discovery import product_link
from scripts.wishlist_domain import source_host
from scripts.wishlist_extract import MAX_BYTES, PRODUCT_PATHS, Document, ExtractionError, extract, gtin_key, identity, visible_nodes
from scripts.wishlist_media import DELONGHI, IMAGE_TYPES, MAX_IMAGE_BYTES, image_url, valid_image
from scripts.wishlist_money import valid_original
from scripts.wishlist_protocol import MAX_FRAME, decode

TIMEOUT = 10
WEBER = "www.weber.com"
WEBER_MAX_BYTES = 1024 * 1024
CURL_HOSTS = frozenset({"www.kulina.cz"})
REQUIRED_EVIDENCE = {"momenti-microdata-v1": "microdata", SHOPIFY_ADAPTER: "storefront_api",
                     "ifantazie-microdata-v1": "microdata", "alza-public-price-v1": "jsonld",
                     "intimissimi-public-price-v1": "jsonld", VILGAIN_ADAPTER: "jsonld",
                     KULINA_ADAPTER: "heureka_feed", POTTEN_ADAPTER: "jsonld", DATART_ADAPTER: "jsonld",
                     FLAMARO_ADAPTER: "jsonld", MAGNUM_ADAPTER: "jsonld", MIRONET_ADAPTER: "jsonld",
                     HOMEWARE_ADAPTER: "html", DELONGHI_ADAPTER: "jsonld"}


class FetchError(ValueError):
    """Only fixed diagnostic codes leave the worker."""


def failure(reason, *, status="failed", http_status=None, retry_after=0):
    return {"status": status, "reason": reason, "http_status": http_status, "retry_after": retry_after}


def offer_result(candidate, adapter, host, *, retry_after=0, preview=False, identify=False):
    evidence = candidate.get("evidence", [])
    accepted_evidence = REQUIRED_EVIDENCE[adapter] in evidence or (adapter == KULINA_ADAPTER and "microdata" in evidence)
    if candidate["status"] != "extracted" or not accepted_evidence:
        return failure("offer_unverified", http_status=200)
    offer = candidate["offer"].copy()
    reason = "source_out_of_stock" if offer["price"] is None else "structured_offer_candidate"
    result = {"status": "ok", "reason": reason, "http_status": 200, "retry_after": retry_after, "offer": offer}
    picture = offer.pop("image_url", None) or candidate.get("image_url")
    gtin = offer.pop("gtin", None)
    original = offer.pop("original_price", None) or candidate.get("original_price")
    if identify and adapter == FLAMARO_ADAPTER and (article := offer.pop("weber_article", None)):
        gtin, manufacturer_retry = fetch_weber_gtin(article)
        result["retry_after"] = max(retry_after, manufacturer_retry)
    if picture:
        result["image_url"] = picture
    if valid_original(original, offer["price"]):
        result["original_price"] = original
    validate_result(result, shop=host)
    if preview and "variant_url" in candidate:
        result["variant_url"] = candidate["variant_url"]
    if identify and gtin:
        result["gtin"] = gtin
    return result


def public_address(value):
    try:
        address = ipaddress.ip_address(value)
        if (not address.is_global or address.is_multicast or address.is_reserved
                or address.is_unspecified or address.is_loopback or "%" in value):
            return False
        if address.version == 6:
            if (address.ipv4_mapped is not None or address.sixtofour is not None or address.teredo is not None
                    or address in ipaddress.ip_network("64:ff9b::/96")
                    or address in ipaddress.ip_network("64:ff9b:1::/48")):
                return False
        return True
    except ValueError:
        return False


def resolve(host):
    addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    if (not addresses or len(addresses) > 32
            or any(family not in (socket.AF_INET, socket.AF_INET6) or not public_address(endpoint[0])
                   or endpoint[1] != 443 for family, _, _, _, endpoint in addresses)):
        raise FetchError("destination_denied")
    return addresses[0]


def connection(host, *, max_bytes=MAX_BYTES, timeout=TIMEOUT):
    family, kind, protocol, _, endpoint = resolve(host)
    if host in CURL_HOSTS:
        return CurlConnection(host, endpoint, max_bytes=max_bytes)
    raw = socket.socket(family, kind, protocol)
    raw.settimeout(timeout)
    try:
        # Connect the exact checked sockaddr. Never resolve the host a second time.
        raw.connect(endpoint)
        if ipaddress.ip_address(raw.getpeername()[0]) != ipaddress.ip_address(endpoint[0]):
            raise FetchError("destination_denied")
        context = ssl.create_default_context()
        secure = context.wrap_socket(raw, server_hostname=host)
        client = http.client.HTTPSConnection(host, timeout=timeout, context=context)
        client.sock = secure
        return client
    except BaseException:
        raw.close()
        raise


class CurlConnection:
    """Bounded HTTP/2 transport; the caller has validated the entire DNS answer."""

    def __init__(self, host, endpoint, *, max_bytes=MAX_BYTES):
        if host not in CURL_HOSTS or endpoint[1] != 443 or not public_address(endpoint[0]):
            raise FetchError("destination_denied")
        self.host, self.address = host, endpoint[0]
        self.max_bytes = max_bytes
        self.response = None

    def request(self, method, path, *, headers):
        if (method != "GET" or not path.startswith("/") or "\\" in path or "#" in path
                or any(ord(c) <= 32 or ord(c) == 127 for c in path)):
            raise FetchError("destination_denied")
        environment = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}
        try:
            version = subprocess.run(["/usr/bin/curl", "--disable", "--version"],
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     env=environment, timeout=3, check=False)
            match = re.match(rb"curl (\d+)\.(\d+)\.(\d+) ", version.stdout)
            if (version.returncode or not match or tuple(map(int, match.groups())) < (8, 4, 0)
                    or not re.search(rb"^Features:.*\bHTTP2\b", version.stdout, re.MULTILINE)):
                raise FetchError("network_failed")
            address = "[" + self.address + "]" if ":" in self.address else self.address
            with tempfile.TemporaryDirectory(prefix="haven-wishlist-curl-") as temporary:
                header_path = Path(temporary) / "headers"
                argv = ["/usr/bin/curl", "--disable", "--silent", "--fail", "--http2", "--globoff",
                        "--path-as-is", "--no-netrc", "--disallow-username-in-url",
                        "--proxy", "", "--noproxy", "*", "--proto", "=https",
                        "--max-redirs", "0", "--retry", "0", "--connect-timeout", "10",
                        "--max-time", "30", "--speed-limit", "1", "--speed-time", "10",
                        "--max-filesize", str(self.max_bytes), "--resolve", self.host + ":443:" + address,
                        "--dump-header", str(header_path)]
                for key, value in headers.items():
                    if any(c in key + value for c in "\r\n\x00"):
                        raise FetchError("destination_denied")
                    argv.extend(["--header", key + ": " + value])
                # Source URLs stay out of argv/diagnostics; disable config, netrc,
                # proxies, globbing, retries and automatic redirects explicitly.
                url = ("https://" + self.host + path).replace('"', '\\"')
                argv.extend(["--config", "-"])
                completed = subprocess.run(argv, input=('url = "' + url + '"\n').encode(),
                                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                           env=environment, timeout=32, check=False)
                if completed.returncode == 63 or len(completed.stdout) > self.max_bytes:
                    raise FetchError("document_limit")
                if completed.returncode not in (0, 22):
                    raise FetchError("fetch_timeout" if completed.returncode == 28 else "network_failed")
                with header_path.open("rb") as stream:
                    raw = stream.read(65537)
                if len(raw) > 65536:
                    raise FetchError("document_limit")
                blocks = raw.split(b"\r\n\r\n")
                if blocks[-1] or not 2 <= len(blocks) <= 7:
                    raise FetchError("invalid_document")
                status = None
                for index, block in enumerate(blocks[:-1]):
                    line, _, fields = block.partition(b"\r\n")
                    match = re.fullmatch(rb"HTTP/(?:1\.[01]|2) ([1-5][0-9]{2})(?: [^\r\n]*)?", line)
                    if not match:
                        raise FetchError("invalid_document")
                    status = int(match[1])
                    if index < len(blocks) - 2 and not 100 <= status < 200:
                        raise FetchError("invalid_document")
                    message = http.client.parse_headers(io.BytesIO(fields + b"\r\n\r\n"))
                    if message.defects:
                        raise FetchError("invalid_document")
                if (status < 200 or (completed.returncode == 22) != (status >= 400)):
                    raise FetchError("invalid_document")
                self.response = CurlResponse(status, message, completed.stdout)
        except subprocess.TimeoutExpired:
            raise FetchError("fetch_timeout") from None

    def getresponse(self):
        if self.response is None:
            raise FetchError("invalid_document")
        return self.response

    def close(self):
        if self.response is not None:
            self.response.body.close()


class CurlResponse:
    def __init__(self, status, headers, body):
        self.status, self.headers, self.body = status, headers, io.BytesIO(body)

    def getheader(self, name, default=None):
        values = self.headers.get_all(name)
        return default if values is None else ", ".join(values)

    def getheaders(self):
        return list(self.headers.items())

    def read(self, size):
        return self.body.read(size)


def retry_delay(value, now=None):
    if not isinstance(value, str) or len(value) > 100:
        return 0
    try:
        if value.isascii() and value.isdecimal():
            return min(int(value), 31536000)
        instant = parsedate_to_datetime(value)
        if instant.utcoffset() is None:
            return 0
        return min(max(0, int((instant - (now or datetime.now(UTC))).total_seconds()) + 1), 31536000)
    except (ValueError, TypeError, OverflowError):
        return 0


def weber_product_path(link, article):
    url = urlsplit(urljoin(f"https://{WEBER}", link))
    path = unquote(url.path, errors="strict")
    if (url.scheme != "https" or url.netloc != WEBER or url.query or url.fragment
            or not re.fullmatch(r"[A-Za-z0-9/%_-]+\.html", url.path)
            or not re.fullmatch(rf"/CZ/cs/(?:[\w-]+/)*{article}\.html", path)):
        raise ExtractionError("offer_unverified")
    return url.path


def weber_page_gtin(body, path, article):
    page = Document()
    page.feed(body.decode("utf-8-sig"))
    page.close()
    canonicals = [node.attrs.get("href") for node in page.nodes
                  if node.tag == "link" and node.attrs.get("rel") == "canonical"]
    details = [node for node in visible_nodes(page.root)
               if node.tag == "div" and {"product-detail", "product-wrapper"} <= set((node.attrs.get("class") or "").split())]
    if (len(canonicals) != 1 or not canonicals[0] or weber_product_path(canonicals[0], article) != path
            or len(details) != 1 or details[0].attrs.get("data-pid") != article):
        return None
    upc = details[0].attrs.get("data-upc")
    return upc if gtin_key(upc) else None


def fetch_weber_gtin(article):
    if not re.fullmatch(r"[1-9][0-9]{3,8}", article):
        return None, 0
    path = f"/CZ/cs/{article}.html"
    try:
        for hop in range(2):
            client = connection(WEBER, timeout=3)
            try:
                client.request("GET", path, headers={"User-Agent": "HavenWishlistCollector/1.0", "Accept": "text/html",
                                                     "Accept-Encoding": "identity", "Connection": "close"})
                response = client.getresponse()
                retry = retry_delay(response.getheader("Retry-After"))
                if response.status == 429 or retry:
                    return None, max(86400 if response.status == 429 else 0, retry)
                if hop == 0 and response.status in (301, 302, 307, 308):
                    location = response.getheader("Location")
                    if not location or len(location) > 1024 or any(ord(char) <= 32 for char in location):
                        break
                    redirected = weber_product_path(location, article)
                    if redirected == path:
                        break
                    path = redirected
                    continue
                if (response.status != 200
                        or response.getheader("Content-Type", "").split(";", 1)[0].strip().lower() != "text/html"
                        or response.getheader("Content-Encoding", "identity").lower() != "identity"):
                    break
                lengths = [value for key, value in response.getheaders() if key.lower() == "content-length"]
                if lengths and (len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,7}", lengths[0])
                                or int(lengths[0]) > WEBER_MAX_BYTES):
                    break
                body = response.read(WEBER_MAX_BYTES + 1)
                if len(body) <= WEBER_MAX_BYTES and (not lengths or len(body) == int(lengths[0])):
                    return weber_page_gtin(body, path, article), 0
            finally:
                client.close()
    except (OSError, ValueError, RecursionError, http.client.HTTPException):
        pass
    return None, 0


def alza_json(host, path, headers, *, timeout=TIMEOUT):
    """Read one bounded JSON document as (document, retry_after), or as (None, failure)."""
    try:
        client = connection(host, timeout=timeout)
        try:
            client.request("GET", path, headers={"Accept": "application/json", "Accept-Encoding": "identity",
                                                 "Connection": "close"} | headers)
            response = client.getresponse()
            status = response.status
            retry = retry_delay(response.getheader("Retry-After"))
            if status in (401, 403, 429):
                return None, failure("source_http_" + str(status), status="blocked", http_status=status, retry_after=retry)
            if 300 <= status < 400:
                return None, failure("redirect_denied", http_status=status)
            if status != 200:
                return None, failure("source_http_error", http_status=status, retry_after=retry)
            if response.getheader("Content-Encoding", "identity").lower() != "identity":
                return None, failure("unsupported_encoding", http_status=status)
            if response.getheader("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
                return None, failure("unsupported_content_type", http_status=status)
            body = response.read(alza_history.MAX_BYTES + 1)
            if len(body) > alza_history.MAX_BYTES:
                return None, failure("document_limit", http_status=status)
            return decode(body, limit=alza_history.MAX_BYTES), retry
        finally:
            client.close()
    except FetchError as error:
        return None, failure(str(error))
    except (OSError, http.client.HTTPException):
        return None, failure("network_failed")
    except (ValueError, UnicodeError, RecursionError):
        return None, failure("offer_unverified")


def fetch_alza(url):
    """Read the current offer from Alza and earlier days from Hlídač shopů, which also covers an Alza refusal."""
    unreadable = (IndexError, KeyError, ValueError, TypeError, AttributeError, OverflowError, RecursionError)
    try:
        item_id, public_url = alza_history.product(url)
    except unreadable:
        return failure("offer_unverified")
    now = datetime.now(UTC)
    offer = original = picture = code = None
    document, state = alza_json(alza_history.SHOP, f"/Services/RestService.svc/v13/product/{item_id}?country=CZ",
                                alza_history.APP_HEADERS, timeout=3)
    if document is None:
        retry = state["retry_after"]
    else:
        retry = state
        try:
            offer, original, picture, code = alza_history.read_offer(document, item_id)
        except unreadable:
            pass
    document, state = alza_json(alza_history.SOURCE, "/v2/detail?" + urlencode({"url": public_url}),
                                {"User-Agent": "HavenWishlistCollector/1.0"}, timeout=3 if offer else TIMEOUT)
    if document is None and offer is None:
        return state | {"retry_after": max(retry, state["retry_after"])}
    if document is not None:
        retry = max(retry, state)
    try:
        if offer is None:
            offer, history = alza_history.read_series(document, item_id, now)
            original = alza_history.stated_original(document, offer["price"])
            picture = document["metadata"].get("imageUrl")
        else:
            days = {}
            if document is not None:
                try:
                    days = alza_history.read_days(document, item_id, now)[1]
                except unreadable:
                    pass  # Earlier days are optional once the shop has stated the current price.
            history = alza_history.with_today(days, offer["price"], now)
        result = {"status": "ok", "reason": "structured_offer_candidate", "http_status": 200,
                  "retry_after": retry, "offer": offer, "history": history}
        if original:
            result["original_price"] = original
        if code:
            result["discount_code"] = code
        if picture := image_url(alza_history.SHOP, picture):
            result["image_url"] = picture
        validate_result(result, shop=alza_history.SHOP)
        return result
    except unreadable:
        return failure("offer_unverified", retry_after=retry)


def read_kulina_feed(host):
    from scripts.wishlist_kulina import MAX_WIRE_BYTES

    client = connection(host, max_bytes=MAX_WIRE_BYTES)
    try:
        client.request("GET", "/heureka/export/products.xml", headers={
            "User-Agent": "HavenWishlistCollector/1.0", "Accept": "application/xml,text/xml",
            "Accept-Encoding": "gzip", "Connection": "close",
        })
        response = client.getresponse()
        status = response.status
        retry = retry_delay(response.getheader("Retry-After"))
        if status in (401, 403, 429):
            return failure("source_http_" + str(status), status="blocked", http_status=status, retry_after=retry), None
        if status != 200 or retry:
            return failure("source_http_error", http_status=status, retry_after=retry), None
        encoding = response.getheader("Content-Encoding", "identity").lower()
        if encoding not in ("gzip", "identity"):
            return failure("unsupported_encoding", http_status=status), None
        content_type = response.getheader("Content-Type", "").split(";", 1)[0].strip().lower()
        if content_type not in ("text/xml", "application/xml"):
            return failure("unsupported_content_type", http_status=status), None
        return {"http_status": status, "retry_after": 0}, (response.read(MAX_WIRE_BYTES + 1), encoding)
    finally:
        client.close()


def fetch_kulina(url, host, *, identify=False):
    from scripts.wishlist_kulina import product_identity, public_offer

    requested = product_identity(url)
    result, feed = read_kulina_feed(host)
    if feed is None:
        return result
    body, encoding = feed
    try:
        offer = public_offer(body, requested, encoding)
        return offer_result({"status": "extracted", "evidence": ["heureka_feed"], "offer": offer},
                            KULINA_ADAPTER, host, identify=identify)
    except ExtractionError as error:
        reason = str(error)
        return failure(reason if reason in ("document_limit", "invalid_document") else "offer_unverified", http_status=200)
    except ValueError:
        return failure("offer_unverified", http_status=200)


def search_kulina_catalog(query):
    from scripts.wishlist_kulina import HOST, catalog_links

    result = {"http_status": None, "retry_after": 0, "urls": None}
    if not gtin_key(query):
        return result
    try:
        status, feed = read_kulina_feed(HOST)
        result.update(http_status=status["http_status"], retry_after=status["retry_after"])
        if feed is not None:
            result["urls"] = catalog_links(*feed, query)
    except (OSError, http.client.HTTPException, ValueError):
        pass
    return result


def fetch(url, adapter, *, preview=False, identify=False):
    if adapter == alza_history.ADAPTER:
        return fetch_alza(url)
    if adapter == SHOPIFY_ADAPTER:
        from scripts.wishlist_shopify import fetch_offer

        return fetch_offer(url, preview=preview, identify=identify)
    if adapter != KULINA_ADAPTER:
        return fetch_product_page(url, adapter, preview=preview, identify=identify)

    from scripts.wishlist_kulina import HOST, product_identity

    try:
        product_identity(url)
        direct = fetch_product_page(url, adapter, preview=preview, identify=identify)
        if direct["status"] == "ok" or direct["retry_after"] or direct["http_status"] not in (200, 403, 404):
            return direct
        # The merchant's published feed is a separate source for an unavailable or unverified page.
        return fetch_kulina(url, HOST, identify=identify)
    except FetchError as error:
        return failure(str(error))
    except (OSError, http.client.HTTPException):
        return failure("network_failed")
    except (ValueError, TypeError, UnicodeError, OverflowError, RecursionError):
        return failure("offer_unverified")


def fetch_product_page(url, adapter, *, preview=False, identify=False):
    try:
        host = source_host(url)
        if adapter == "unsupported":
            return failure("unsupported_shop", status="unsupported")
        if ADAPTERS.get(host) != adapter:
            raise FetchError("destination_denied")
        if (host in PRODUCT_PATHS or host == DELONGHI) and not product_link(host, url):
            raise FetchError("destination_denied")
        parse_vilgain = None
        if adapter == VILGAIN_ADAPTER:
            from scripts import wishlist_vilgain
            wishlist_vilgain.product_path(url)
            parse_vilgain = wishlist_vilgain.public_offer
        original = identity(url)
        current = url
        for hop in range(4):
            if source_host(current) != host or identity(current) != original:
                raise FetchError("redirect_denied")
            parsed = urlsplit(current)
            path = (parsed.path or "/") + ("?" + parsed.query if parsed.query else "")
            client = connection(host)
            try:
                client.request("GET", path, headers={
                    "User-Agent": "HavenWishlistCollector/1.0", "Accept": "text/html,application/xhtml+xml",
                    "Accept-Encoding": "identity", "Connection": "close",
                })
                response = client.getresponse()
                status = response.status
                retry = retry_delay(response.getheader("Retry-After"))
                if adapter in (DATART_ADAPTER, DELONGHI_ADAPTER, FLAMARO_ADAPTER, HOMEWARE_ADAPTER, KULINA_ADAPTER,
                               MAGNUM_ADAPTER, MIRONET_ADAPTER) and retry and status not in (401, 403, 429):
                    return failure("source_http_error", http_status=status, retry_after=retry)
                if status in (301, 302, 303, 307, 308):
                    location = response.getheader("Location")
                    if hop == 3 or not location or len(location) > 4096:
                        raise FetchError("redirect_denied")
                    current = urljoin(current, location)
                    # The next iteration validates syntax, identity and newly resolved addresses.
                    continue
                if status in (401, 403, 429):
                    return failure("source_http_" + str(status), status="blocked", http_status=status, retry_after=retry)
                if status != 200:
                    return failure("source_http_error", http_status=status, retry_after=retry)
                if response.getheader("Content-Encoding", "identity").lower() != "identity":
                    return failure("unsupported_encoding", http_status=status)
                content_type = response.getheader("Content-Type", "").split(";", 1)[0].strip().lower()
                if content_type not in ("text/html", "application/xhtml+xml"):
                    return failure("unsupported_content_type", http_status=status)
                sizes = [value for key, value in response.getheaders() if key.lower() == "content-length"]
                if sizes and (len(sizes) != 1 or not sizes[0].isascii() or not sizes[0].isdecimal()
                              or len(sizes[0]) > 10 or int(sizes[0]) > MAX_BYTES):
                    return failure("document_limit", http_status=status)
                html = response.read(MAX_BYTES + 1)
                if len(html) > MAX_BYTES:
                    return failure("document_limit", http_status=status)
                if sizes and len(html) != int(sizes[0]):
                    return failure("invalid_document", http_status=status)
                if adapter == "alza-public-price-v1":
                    from scripts.wishlist_alza import public_offer
                    candidate = {"status": "extracted", "evidence": ["jsonld"], "offer": public_offer(html, url)}
                elif adapter == "intimissimi-public-price-v1":
                    from scripts.wishlist_intimissimi import colour_variants, public_offer
                    try:
                        offer = public_offer(html, url, include_image=True)
                    except ExtractionError:
                        if preview:
                            variants = colour_variants(html, url)
                            return failure("offer_unverified", http_status=status, retry_after=retry) | {"variants": variants}
                        raise
                    candidate = {"status": "extracted", "evidence": ["jsonld"], "offer": offer}
                elif adapter == HOMEWARE_ADAPTER:
                    from scripts.wishlist_homeware import public_offer
                    candidate = {"status": "extracted", "evidence": ["html"], "offer": public_offer(html, url)}
                elif adapter == DELONGHI_ADAPTER:
                    from scripts.wishlist_delonghi import public_offer
                    candidate = {"status": "extracted", "evidence": ["jsonld"], "offer": public_offer(html, url)}
                elif parse_vilgain is not None:
                    candidate = parse_vilgain(html, url)
                else:
                    candidate = extract(html, url, identify=identify)
                return offer_result(candidate, adapter, host, retry_after=retry, preview=preview, identify=identify)
            finally:
                client.close()
        raise FetchError("redirect_denied")
    except FetchError as error:
        return failure(str(error))
    except (OSError, http.client.HTTPException):
        return failure("network_failed")
    except (ValueError, TypeError, UnicodeError, OverflowError, RecursionError):
        return failure("offer_unverified")


def fetch_image(shop, url):
    url = image_url(shop, url)
    if not url:
        return {}
    parsed = urlsplit(url)
    client = connection(parsed.hostname, max_bytes=MAX_IMAGE_BYTES)
    try:
        path = parsed.path + ("?" + parsed.query if parsed.query else "")
        client.request("GET", path, headers={
            "User-Agent": "HavenWishlistCollector/1.0", "Accept": "image/jpeg,image/png,image/webp",
            "Accept-Encoding": "identity", "Connection": "close",
        })
        response = client.getresponse()
        if response.status != 200 or response.getheader("Content-Encoding", "identity").lower() != "identity":
            return {"retry_after": max(86400 if response.status == 429 else 0,
                                       retry_delay(response.getheader("Retry-After")))}
        mime = response.getheader("Content-Type", "").split(";", 1)[0].strip().lower()
        if mime not in IMAGE_TYPES:
            return {}
        lengths = [value for key, value in response.getheaders() if key.lower() == "content-length"]
        if lengths and (len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,7}", lengths[0])
                        or int(lengths[0]) > MAX_IMAGE_BYTES):
            return {}
        body = response.read(MAX_IMAGE_BYTES + 1)
        if (not lengths or len(body) == int(lengths[0])) and valid_image(mime, body):
            return {"mime": mime, "body": base64.b64encode(body).decode("ascii")}
        return {}
    finally:
        client.close()


def main():
    try:
        request = decode(sys.stdin.buffer.read(MAX_FRAME + 1))
        if sys.argv[1:] == ["--image"] and set(request) == {"shop", "url"}:
            result = fetch_image(request["shop"], request["url"])
        elif sys.argv[1:] in (["--preview"], ["--identify"]) and set(request) == {"url", "adapter"}:
            result = fetch(request["url"], request["adapter"], preview=True, identify=sys.argv[1] == "--identify")
        elif sys.argv[1:] == ["--catalog"] and set(request) == {"shop", "query"}:
            from scripts.wishlist_discovery import catalog
            result = catalog(request["shop"], request["query"])
        elif (sys.argv[1:] or set(request) != {"url", "job"} or not isinstance(request["url"], str)
                or hashlib.sha256(request["url"].encode()).hexdigest() != request["job"]["url_sha256"]):
            raise ValueError("fetch_job")
        else:
            from scripts.wishlist_discovery import IDENTIFIED
            result = fetch(request["url"], request["job"]["adapter"],
                           identify=source_host(request["url"]) in IDENTIFIED)
    except Exception:
        result = failure("invalid_document")
    print(json.dumps(result, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
