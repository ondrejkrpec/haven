"""Read bounded, public store search pages for leads, never for prices or identity."""

import http.client
import json
import re
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit

from scripts.wishlist_extract import (
    DELONGHI_PRODUCT, Document, PRODUCT_PATHS, SHOPIFY_PRODUCT_PATH, has_class, identity, visible_nodes,
)
from scripts.wishlist_media import DATART, DELONGHI, FLAMARO, MAGNUM, POTTEN, SHOPIFY, may_be_shopify

KULINA = "www.kulina.cz"
SHOPTET = frozenset({"www.momenti.cz", "www.ifantazie.cz"})
CATALOGS = SHOPTET | SHOPIFY | {DATART, FLAMARO, KULINA, MAGNUM, POTTEN}
# De'Longhi states exact barcodes, but its own search does not find them.
IDENTIFIED = CATALOGS | {DELONGHI}
CATALOG_QUERY = re.compile(r"[^\W_][\w -]{1,95}", re.UNICODE)
MAX_RESULTS = 3
MAX_BYTES = 2 * 1024 * 1024
TRACKING = frozenset({"_pos", "_psq", "_psid", "_ss", "srsltid", "gclid", "gbraid", "wbraid", "gad_source", "gad_campaignid", "fbclid"})


def product_link(shop, value):
    if not isinstance(value, str) or not 1 <= len(value) <= 1024 or any(ord(char) < 33 for char in value):
        return None
    if not value.startswith(("/", "https://")) or value.startswith("//") or "\\" in value:
        return None
    try:
        parsed = urlsplit(urljoin(f"https://{shop}", value))
        if (parsed.scheme != "https" or parsed.netloc != shop or parsed.fragment):
            return None
        if shop == DELONGHI:
            _, path, query = identity(parsed.geturl())
            return f"https://{shop}{parsed.path}?pid={query[0][1]}" if path == DELONGHI_PRODUCT else None
        if shop in PRODUCT_PATHS:
            _, path, query = identity(parsed.geturl())
            return f"https://{shop}{path}" if not query and PRODUCT_PATHS[shop].fullmatch(path) else None
        path = parsed.path.rstrip("/")
        if may_be_shopify(shop) and (product := SHOPIFY_PRODUCT_PATH.fullmatch(path)):
            path = product[1]
        if not re.fullmatch(r"/(?:products/)?[a-z0-9][a-z0-9-]*", path):
            return None
        query = parse_qsl(parsed.query, keep_blank_values=True, max_num_fields=12)
    except ValueError:
        return None
    if (shop in SHOPTET or shop == KULINA) and not query and re.fullmatch(r"/[a-z0-9][a-z0-9-]*/?", parsed.path):
        return f"https://{shop}{parsed.path.rstrip('/')}/"
    if not may_be_shopify(shop) or not path.startswith("/products/"):
        return None
    params = [(key, value) for key, value in query if key not in TRACKING
              and not key.lower().startswith("utm_")]
    if params and (len(params) != 1 or params[0][0] != "variant" or not re.fullmatch(r"[1-9][0-9]{0,19}", params[0][1])):
        return None
    return f"https://{shop}{path}" + ("?" + urlencode(params) if params else "")


def potten_links(page, query):
    models = []
    for node in page.nodes:
        if node.tag != "script":
            continue
        match = re.match(r"\s*const productListModel = ", node.text())
        if match:
            model, _ = json.JSONDecoder().raw_decode(node.text(), match.end())
            if isinstance(model, dict) and model.get("searchTerm") == query:
                models.append(model)
    if len(models) != 1 or not isinstance(models[0].get("products"), list):
        raise ValueError("catalog_products")
    return (product.get("productUrl") for product in models[0]["products"] if isinstance(product, dict))


def datart_links(page, query):
    results = [node for node in visible_nodes(page.root) if node.attrs.get("data-query") == query
               and "js-search-page" in (node.attrs.get("class") or "").split()]
    if len(results) != 1:
        raise ValueError("catalog_products")
    nodes = list(visible_nodes(results[0]))
    lists = [node for node in nodes if node.attrs.get("id") == "snippet--productBoxList"]
    if not lists and any(node.attrs.get("data-query") == query
                         and "search-page-no-results" in (node.attrs.get("class") or "").split() for node in nodes):
        return ()
    if len(lists) != 1:
        raise ValueError("catalog_products")
    return (node.attrs.get("href") for node in visible_nodes(lists[0]) if node.tag == "a"
            and "product-box-link-box" in (node.attrs.get("class") or "").split())


def flamaro_links(page, query):
    results = [node for node in visible_nodes(page.root) if node.tag == "main"]
    if len(results) != 1:
        raise ValueError("catalog_products")
    nodes = list(visible_nodes(results[0]))
    headings = [" ".join(node.text().split()) for node in nodes if node.tag == "h1"]
    if headings != [f'Výsledky vyhledávání "{query}"']:
        raise ValueError("catalog_products")
    lists = [node for node in nodes if node.attrs.get("id") == "items"]
    if not lists and "Na Vámi zadaný výraz nebyl nalezen žádný výsledek" in results[0].text():
        return ()
    if len(lists) != 1:
        raise ValueError("catalog_products")
    return (node.attrs.get("href") for node in visible_nodes(lists[0]) if node.tag == "a"
            and "item-link" in (node.attrs.get("class") or "").split())


def magnum_links(page, query):
    results = [node for node in visible_nodes(page.root) if node.tag == "main"]
    if len(results) != 1:
        raise ValueError("catalog_products")
    nodes = list(visible_nodes(results[0]))
    if [" ".join(node.text().split()) for node in nodes if node.tag == "h1"] != ["Vyhledávání " + query]:
        raise ValueError("catalog_products")
    return (node.attrs.get("href") for node in nodes if node.tag == "a" and has_class(node, "product-item-link"))


def links(shop, body, query=None):
    page = Document()
    page.feed(body.decode("utf-8-sig"))
    page.close()
    if shop == DATART:
        found = datart_links(page, query)
    elif shop == FLAMARO:
        found = flamaro_links(page, query)
    elif shop == MAGNUM:
        found = magnum_links(page, query)
    elif shop == POTTEN:
        found = potten_links(page, query)
    else:
        found = (node.attrs.get("href") for node in page.nodes if node.tag == "a"
                 and node.attrs.get("data-micro") == "url" and "name" in (node.attrs.get("class") or "").split())
    return list(dict.fromkeys(url for value in found if (url := product_link(shop, value))))[:MAX_RESULTS]


def catalog(shop, query):
    from scripts.wishlist_fetch import connection, retry_delay, search_kulina_catalog

    result = {"http_status": None, "retry_after": 0, "urls": None}
    if (not isinstance(shop, str) or shop not in CATALOGS or not isinstance(query, str)
            or not CATALOG_QUERY.fullmatch(query)):
        return result
    if shop == KULINA:
        return search_kulina_catalog(query)
    if shop in SHOPIFY:
        from scripts.wishlist_shopify import search

        return search(shop, query)
    if shop == DATART:
        path = "/vyhledavani?" + urlencode({"q": query})
        media = "text/html"
    elif shop == FLAMARO:
        path = "/vyhledavani/vyhledej.htm?" + urlencode({"search": query})
        media = "text/html"
    elif shop == MAGNUM:
        path = "/vyhledavani?" + urlencode({"searchtext": query})
        media = "text/html"
    elif shop == POTTEN:
        path = "/search?" + urlencode({"s": query})
        media = "text/html"
    else:
        path = "/vyhledavani/?" + urlencode({"string": query})
        media = "text/html"
    try:
        client = connection(shop)
        try:
            client.request("GET", path, headers={"User-Agent": "HavenWishlistCollector/1.0", "Accept": media,
                                                  "Accept-Encoding": "identity", "Connection": "close"})
            response = client.getresponse()
            result.update(http_status=response.status, retry_after=retry_delay(response.getheader("Retry-After")))
            if (response.status == 200 and not result["retry_after"]
                    and response.getheader("Content-Type", "").split(";", 1)[0].strip().lower() == media
                    and response.getheader("Content-Encoding", "identity").lower() == "identity"):
                body = response.read(MAX_BYTES + 1)
                if len(body) <= MAX_BYTES:
                    result["urls"] = links(shop, body, query)
        finally:
            client.close()
    except (OSError, ValueError, TypeError, KeyError, http.client.HTTPException, RecursionError):
        pass
    return result
