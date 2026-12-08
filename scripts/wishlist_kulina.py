"""Read an exact Czech offer from Kulina's public Heureka export."""

import gzip
from io import BytesIO
import re
from xml.parsers import expat
from zlib import error as ZlibError

from scripts.wishlist_extract import ExtractionError, amount, gtin_key, identity

HOST = "www.kulina.cz"
MAX_WIRE_BYTES = 12 * 1024 * 1024
MAX_XML_BYTES = 96 * 1024 * 1024
FIELDS = frozenset({"URL", "ITEM_ID", "PRODUCTNAME", "PRICE_VAT", "DELIVERY_DATE", "SALES_VOUCHER", "ITEM_TYPE", "EAN"})


def product_identity(url):
    requested = identity(url)
    host, path, query = requested
    if host != HOST or query or "#" in url or not re.fullmatch(r"/[a-z0-9][a-z0-9-]*", path):
        raise ExtractionError("offer_unverified")
    return requested


class Catalog:
    def __init__(self, requested, barcode):
        self.requested = requested
        self.barcode = barcode
        self.depth = 0
        self.fields = None
        self.field = None
        self.match = None

    def start(self, tag, _attributes):
        self.depth += 1
        if self.depth > 32 or (self.depth == 1 and tag != "SHOP"):
            raise ExtractionError("invalid_document")
        if self.depth == 2 and tag == "SHOPITEM":
            self.fields = {}
        if self.depth == 3 and self.fields is not None and tag in FIELDS:
            if tag in self.fields:
                raise ExtractionError("invalid_document")
            self.field = tag
            self.fields[tag] = ""
        if self.depth == 4 and self.field:
            if self.field == "URL":
                raise ExtractionError("invalid_document")
            self.fields[self.field] = None
            self.field = None

    def data(self, text):
        if self.field:
            value = self.fields[self.field] + text
            if len(value) > 4096:
                raise ExtractionError("document_limit")
            self.fields[self.field] = value

    def end(self, tag):
        if self.depth == 3:
            self.field = None
        if self.depth == 2 and tag == "SHOPITEM":
            fields = self.fields
            self.fields = None
            url = fields.get("URL", "").strip()
            matches = (gtin_key((fields.get("EAN") or "").strip()) == self.barcode if self.barcode
                       else bool(url) and identity(url) == self.requested)
            if url and "#" not in url and matches:
                if self.match is not None:
                    raise ExtractionError("offer_unverified")
                self.match = fields
        self.depth -= 1


def reject_doctype(*_):
    raise ExtractionError("invalid_document")


def match_offer(body, encoding, *, requested=None, barcode=None):
    if len(body) > MAX_WIRE_BYTES:
        raise ExtractionError("document_limit")
    catalog = Catalog(requested, barcode)
    parser = expat.ParserCreate()
    parser.StartElementHandler, parser.EndElementHandler = catalog.start, catalog.end
    parser.CharacterDataHandler = catalog.data
    parser.StartDoctypeDeclHandler = reject_doctype
    try:
        with (gzip.GzipFile(fileobj=BytesIO(body)) if encoding == "gzip" else BytesIO(body)) as stream:
            size = 0
            while chunk := stream.read(64 * 1024):
                size += len(chunk)
                if size > MAX_XML_BYTES:
                    raise ExtractionError("document_limit")
                parser.Parse(chunk, False)
            parser.Parse(b"", True)
    except (OSError, EOFError, ZlibError, expat.ExpatError):
        raise ExtractionError("invalid_document") from None

    return catalog.match


def catalog_links(body, encoding, barcode):
    if not (key := gtin_key(barcode)):
        return []
    fields = match_offer(body, encoding, barcode=key)
    if fields is None:
        return []
    _, path, _ = product_identity(fields["URL"].strip())
    return [f"https://{HOST}{path}/"]


def public_offer(body, requested, encoding):
    fields = match_offer(body, encoding, requested=requested)
    if fields is None or "SALES_VOUCHER" in fields or ("ITEM_TYPE" in fields and fields["ITEM_TYPE"] != "new"):
        raise ExtractionError("offer_unverified")
    name = " ".join((fields.get("PRODUCTNAME") or "").split())
    sku = (fields.get("ITEM_ID") or "").strip()
    delivery = (fields.get("DELIVERY_DATE") or "").strip()
    if not name or not sku or not re.fullmatch(r"0|[1-9][0-9]{0,2}", delivery):
        raise ExtractionError("offer_unverified")
    price = amount((fields.get("PRICE_VAT") or "").strip().replace(",", "."))
    offer = {"name": name, "sku": sku, "price": price, "currency": "CZK",
             "availability": "in_stock" if delivery == "0" else "backorder", "conditions_verification": "not_verified"}
    barcode = (fields.get("EAN") or "").strip()
    if gtin_key(barcode):
        offer["gtin"] = barcode
    return offer
