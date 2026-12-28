"""Validation shared by the exact-offer extractor and the isolated photo worker."""

import base64
import re
import struct
from urllib.parse import unquote, urljoin, urlsplit

POTTEN = "www.pottenpannen.cz"
DATART = "www.datart.cz"
FLAMARO = "www.flamaro.cz"
MAGNUM = "www.magnumhome.cz"
MIRONET = "www.mironet.cz"
DELONGHI = "www.delonghi.com"
# One operator runs both shops on the same template.
HOMEWARE = frozenset({"www.homeware.cz", "www.ekitchenaid.cz"})
FABINI = "www.fabini.cz"
ROBOROCK = "roborock.cz"
# Shops read through the shared Shopify adapter. Another shop on the platform is one more entry.
SHOPIFY = frozenset({FABINI, ROBOROCK})

# Add a CDN only for its corresponding merchant. Unlisted shops can only use the Shopify CDN.
IMAGE_HOSTS = {
    "www.alza.cz": {"image.alza.cz"},
    "www.momenti.cz": {"www.momenti.cz", "cdn.myshoptet.com"},
    "www.ifantazie.cz": {"www.ifantazie.cz", "cdn.myshoptet.com"},
    "www.intimissimi.com": {"www.intimissimi.com", "static.intimissimi.com", "static.calzedonia.com"},
    "vilgain.cz": {"cdn.vilgain.com"},
    "www.kulina.cz": {"www.kulina.cz"},
    POTTEN: {"pottenpannen-prod-images-azamdsashedcdrf0.a03.azurefd.net"},
    DATART: {"image.datart.cz"},
    FLAMARO: {FLAMARO},
    MAGNUM: {MAGNUM},
    MIRONET: {MIRONET},
    DELONGHI: {"dam.delonghi.com"},
    **{shop: {shop} for shop in HOMEWARE},
    **{shop: {shop, "cdn.shopify.com"} for shop in SHOPIFY},
}
MAX_IMAGE_BYTES = 512 * 1024
MAX_IMAGE_SIDE = 4096
MAX_IMAGE_PIXELS = 2048 * 2048
IMAGE_FRAME_LIMIT = 4 * ((MAX_IMAGE_BYTES + 2) // 3) + 1024
IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp"}
INTIMISSIMI_ORIGINAL = re.compile(
    r"/on/demandware\.static/-/Sites-INT_EC_COM/default/dw[0-9a-f]{8}/images/[A-Za-z0-9_-]+\.jpe?g"
)
POTTEN_IMAGE = re.compile(
    r"/PottenPannenPROD/ppmedia/sharedmedia/pottenpannencz/pimicsimages/products/"
    r"(?P<sku>[a-z0-9-]{1,100})/[a-zA-Z0-9_-]+\.(?:jpg|jpeg|png|webp)"
)
MAGNUM_IMAGE = re.compile(r"/Magnum/media/static-media/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})@w800\.jpg")
MIRONET_IMAGE = re.compile(r"/Foto/s[0-9]/([0-9]{1,12})\.(?:jpg|webp)")
HOMEWARE_IMAGE = re.compile(r"/images/sklady/2_([\w.-]+\.(?:jpe?g|png|webp))", re.ASCII | re.IGNORECASE)
DELONGHI_IMAGE = re.compile(r"/600x600/assets/[0-9]{1,12}")
DATART_IMAGE = re.compile(r"/foto/(?:500|600|800)/[0-9]/[0-9]/[0-9]/(product_[0-9]{1,12}\.jpg)")


def may_be_shopify(shop):
    """An unlisted shop may run on Shopify too. Its API answer decides; other supported shops are never tried."""
    return shop in SHOPIFY or shop not in IMAGE_HOSTS


def image_url(shop, value):
    if (not isinstance(value, str) or len(value) > 1024
            or not value.isascii() or any(ord(c) <= 32 or ord(c) == 127 for c in value)
            or "\\" in value):
        return None
    try:
        parsed = urlsplit(value)
        if (parsed.scheme != "https" or parsed.hostname not in IMAGE_HOSTS.get(shop, {"cdn.shopify.com"})
                or parsed.port not in (None, 443) or parsed.username is not None
                or parsed.password is not None or parsed.fragment
                or (shop not in ("vilgain.cz", DELONGHI) and not re.search(r"\.(?:jpe?g|png|webp)\Z", parsed.path, re.IGNORECASE))):
            return None
        if shop == "vilgain.cz" and not (
                re.fullmatch(r"/image/product/facebook-preview/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
                             r"(?:-[0-9]+)?(?:\.(?:jpe?g|png|webp))?", parsed.path)
                and re.fullmatch(r"v=[0-9]{1,12}", parsed.query)):
            return None
        if shop == "www.alza.cz" and (parsed.query or not re.fullmatch(
                r"/products/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+\.(?:jpe?g|png|webp)", parsed.path, re.IGNORECASE)):
            return None
        if shop == "www.kulina.cz" and not re.fullmatch(
                r"/user/shop/big/[0-9]+(?:-[0-9]+)?_[a-z0-9-]+\.(?:jpe?g|png|webp)", parsed.path):
            return None
        if shop == POTTEN and (parsed.query not in ("", "f=WebP&w=1000&q=85")
                               or not POTTEN_IMAGE.fullmatch(parsed.path)):
            return None
        if shop == DATART and (parsed.query or not DATART_IMAGE.fullmatch(parsed.path)):
            return None
        for shops, pattern in (({MAGNUM}, MAGNUM_IMAGE), ({MIRONET}, MIRONET_IMAGE), (HOMEWARE, HOMEWARE_IMAGE),
                               ({DELONGHI}, DELONGHI_IMAGE)):
            if shop in shops and (parsed.query or not pattern.fullmatch(parsed.path)):
                return None
        if shop == FLAMARO and (parsed.query or not re.fullmatch(
                r"/files/products_images/large/[a-z0-9]/[\w .,+()-]+\.(?:jpe?g|png|webp)",
                unquote(parsed.path, errors="strict"), re.IGNORECASE)):
            return None
        if shop == "www.ifantazie.cz" and parsed.hostname == "cdn.myshoptet.com":
            if not re.fullmatch(r"/usr/www\.ifantazie\.cz/user/shop/(?:big|detail|orig)/[\w .~()+-]+",
                                unquote(parsed.path, errors="strict")):
                return None
        if may_be_shopify(shop) and not re.fullmatch(
                (r"/s/files/1(?:/[0-9]{4}){3}" if parsed.hostname == "cdn.shopify.com" else "/cdn/shop")
                + r"/(?:files|products)/[\w .,()+~-]+", unquote(parsed.path, errors="strict")):
            return None
        if (shop == parsed.hostname == "www.intimissimi.com" and INTIMISSIMI_ORIGINAL.fullmatch(parsed.path)):
            return f"https://www.intimissimi.com/dw/image/v2/BHHR_PRD{parsed.path}?sw=600&sfrm=jpeg"
    except ValueError:
        return None
    return value


def product_image(product, source_url):
    images = product.get("image", [])
    images = images if isinstance(images, list) else [images]
    shop = urlsplit(source_url).hostname
    for value in images[:16]:
        if isinstance(value, dict):
            value = value.get("contentUrl") or value.get("url")
        if isinstance(value, list):
            value = value[0] if value else None
        if isinstance(value, str) and len(value) <= 1024 and value and value == value.strip():
            try:
                approved = image_url(shop, urljoin(source_url, value))
            except ValueError:
                continue
            if approved:
                if shop == POTTEN:
                    sku = product.get("sku")
                    path = POTTEN_IMAGE.fullmatch(urlsplit(approved).path)
                    if not isinstance(sku, str) or path is None or path.group("sku") != sku.lower():
                        continue
                return approved
    return None


def jpeg_dimensions(data):
    offset = 2
    while offset + 4 < len(data) and data[offset] == 0xFF:
        marker = data[offset + 1]
        if marker == 0xFF:
            offset += 1
            continue
        length = int.from_bytes(data[offset + 2:offset + 4], "big")
        if length < 2 or offset + 2 + length > len(data):
            break
        if marker in (0xC0, 0xC1, 0xC2) and length >= 8:
            return struct.unpack_from(">HH", data, offset + 5)
        if marker in (0xDA, 0xD9):
            break
        offset += 2 + length
    return 0, 0


def dimensions(mime, data):
    if mime == "image/jpeg" and data.startswith(b"\xff\xd8") and data.endswith(b"\xff\xd9"):
        return jpeg_dimensions(data)
    if mime == "image/png" and data.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"):
        return struct.unpack_from(">II", data, 16)
    if (mime == "image/webp" and data.startswith(b"RIFF") and data[8:12] == b"WEBP"
            and int.from_bytes(data[4:8], "little") + 8 == len(data)):
        if data[12:16] == b"VP8 " and data[23:26] == b"\x9d\x01\x2a":
            return tuple(value & 0x3FFF for value in struct.unpack_from("<HH", data, 26))
        if data[12:16] == b"VP8L" and data[20] == 0x2F:
            bits = int.from_bytes(data[21:25], "little")
            return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
        if data[12:16] == b"VP8X" and not data[20] & 0x02:  # No animated WebP.
            return int.from_bytes(data[24:27], "little") + 1, int.from_bytes(data[27:30], "little") + 1
    return 0, 0


def valid_image(mime, data):
    if mime not in IMAGE_TYPES or not 32 <= len(data) <= MAX_IMAGE_BYTES:
        return False
    width, height = dimensions(mime, data)
    return 1 <= min(width, height) and max(width, height) <= MAX_IMAGE_SIDE and width * height <= MAX_IMAGE_PIXELS


def image_content(payload):
    """Only return the declared raster type when it agrees with the bytes."""
    if not isinstance(payload, dict) or not isinstance(payload.get("mime"), str):
        return None
    encoded = payload.get("body")
    if not isinstance(encoded, str) or len(encoded) > IMAGE_FRAME_LIMIT - 1024:
        return None
    try:
        data = base64.b64decode(encoded, validate=True)
    except ValueError:
        return None
    return (data, payload["mime"]) if valid_image(payload["mime"], data) else None
