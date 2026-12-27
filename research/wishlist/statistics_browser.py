"""Opt-in local HTTPS acceptance with synthetic state and an isolated browser profile.

Run as a module after installing research/wishlist/browser-requirements.txt in a
separate environment. Never connects to the pilot or a product shop.
"""

import argparse
import asyncio
from base64 import b64decode
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
import json
import re
from pathlib import Path
import shutil
import ssl
import subprocess
import tempfile
from threading import Event, Thread
from uuid import uuid4
from unittest.mock import patch
from wsgiref.simple_server import WSGIRequestHandler, make_server

from playwright.sync_api import expect, sync_playwright

from scripts import wishlist_offer_search as offer_search
from scripts.wishlist_collection import Collection
from scripts.wishlist_extract import gtin_key
from scripts.wishlist_domain import Wishlist, stamp
from scripts.wishlist_product_preview import PreviewServer
from scripts.wishlist_web_domain import WebApplication
from scripts.wishlist_web_gateway import Application, ROOT

PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGOo7CsEAAL8AXl6GkipAAAAAElFTkSuQmCC"  # One synthetic pixel.
VIEWPORTS = [(3840, 2160), (1920, 1080), (1440, 900), (1280, 800), (1024, 768), (768, 900), (390, 844), (320, 760)]


class QuietHandler(WSGIRequestHandler):
    def log_message(self, *_):
        pass


async def fixture_offer(payload, *, identify=False, **_):
    primary = payload["url"] == "https://www.momenti.cz/synthetic-fixture/"
    if identify and (primary or payload["url"] == "https://www.ifantazie.cz/synthetic-discovery/"):
        return {"status": "ok", "http_status": 200, "retry_after": 0, "gtin": "0000000000017",
                "offer": {"name": "Testovací konvice", "sku": "EXAMPLE-1" if primary else "ALT-1",
                          "price": "750.00" if primary else "725.00", "currency": "CZK", "availability": "in_stock"}}
    if payload["url"].endswith("?dwvar_TOP100_Z_COL_INTU=123A"):
        return {"status": "failed", "http_status": 200, "retry_after": 0, "reason": "offer_unverified",
                "variants": [{"size": "M", "url": "https://www.intimissimi.com/cz/product/synthetic-TOP100+++123AM.html"}]}
    if payload["url"].endswith("/unavailable"):
        return {"status": "failed", "http_status": None, "retry_after": 0}
    name = "Rozpoznaný testovací produkt"
    if payload["url"].endswith("/synthetic-preview"):
        name = "Testovací pánev, ø 26 cm - vícevrstvá nerezová pánev s nepřilnavým keramickým povrchem"
    if payload["url"].endswith("/synthetic-confirm"):
        return {"status": "ok", "reason": "structured_offer_candidate", "http_status": 200, "retry_after": 0,
                "original_price": "800.00", "offer": {
                    "name": name, "sku": "EXAMPLE-2", "price": "640.00", "currency": "CZK",
                    "availability": "in_stock", "conditions_verification": "not_verified"}}
    return {"status": "ok", "reason": "source_out_of_stock", "http_status": 200, "retry_after": 0,
            **({"image_url": "https://www.intimissimi.com/synthetic.png"} if payload["url"].endswith("/synthetic-preview") else {}),
            "offer": {"name": name, "sku": "EXAMPLE-3", "price": None, "currency": None, "availability": "out_of_stock",
                      "conditions_verification": "not_verified"}}


async def fixture_category(_):
    return "home"


async def fixture_discovery_query(_):
    return None


async def fixture_catalog(payload, **_):
    assert gtin_key(payload["query"]) == gtin_key("0000000000017")
    urls = (["https://www.ifantazie.cz/synthetic-discovery/"] if payload["shop"] == "www.ifantazie.cz" else [])
    return {"http_status": 200, "retry_after": 0, "urls": urls}


async def fixture_image(payload, **_):
    return {"mime": "image/png", "body": PNG} if payload["url"].endswith("/synthetic.png") else {}



def observe(collection, price, availability="in_stock", image_url=None, original=None):
    claim = collection.handle({"protocol_version": 1, "operation": "collection.claim", "claim_id": uuid4().hex})
    assert claim["code"] == "ok", claim
    offer = {"name": "Syntetický produkt", "sku": "EXAMPLE-1", "price": price, "currency": "CZK" if price else None,
             "availability": availability, "conditions_verification": "not_verified"}
    result = {"status": "ok", "reason": "structured_offer_candidate" if price else "source_out_of_stock",
              "http_status": 200, "retry_after": 0, "offer": offer}
    if image_url:
        result["image_url"] = image_url
    if original:
        result["original_price"] = original
    completed = collection.handle({"protocol_version": 1, "operation": "collection.complete",
                                   "job": claim["job"], "result": result})
    assert completed["code"] == "ok", completed

def check_offer_choice(context, origin, root, output, audit, errors):
    """Use a separate local writer for each price combination, with the production UI."""
    original = "https://www.momenti.cz/green-kettle/"
    alternative = "https://www.fabini.cz/products/kettle?variant=green"
    label = "Rychlovarná konvice 1,7 l s nastavitelnou teplotou a vyjímatelným filtrem · lesní zelená"
    for case in ("cheaper", "tie", "unavailable", "history"):
        now = datetime.now(timezone.utc) - timedelta(days=1, hours=2)
        domain = Wishlist(root / f"{case}.sqlite3", bot_id="200001", owner_id="100001", web_enabled=True, clock=lambda: now)
        application = WebApplication(domain)
        collection = Collection(domain)
        page = context.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)))

        def call(operation, **args):
            result = application.handle({"protocol_version": 1, "operation": "web." + operation,
                                         "arguments": args, "request_id": uuid4().hex})
            assert result["code"] == "ok", result
            return result

        try:
            added = call("add", url=original, details={"label": label, "category": "home", "purchase_mode": "once"})
            entry_id = added["entry_id"]
            first_at = stamp(now)
            observe(collection, "1000.00")
            now += timedelta(hours=1)
            saved = call("add_offer", entry_id=entry_id, expected_version=added["version"], url=alternative, same_variant=True)
            observe(collection, "810.00")
            now += timedelta(hours=23)
            original_at = stamp(now)
            if case in ("unavailable", "history"):
                observe(collection, None, "out_of_stock")
            else:
                observe(collection, "750.00" if case == "tie" else "1000.00")
            now += timedelta(hours=1)
            if case == "history":
                observe(collection, None, "out_of_stock")
            else:
                observe(collection, "750.00")
            if case == "cheaper":
                for shop, price in (("www.datart.cz", "965.00"), ("www.kulina.cz", "850.00"),
                                    ("www.flamaro.cz", "910.00"), ("www.alza.cz", None)):
                    saved = call("add_offer", entry_id=entry_id, expected_version=saved["version"],
                                 url=f"https://{shop}/kettle-green.html", same_variant=True)
                    observe(collection, price, "in_stock" if price else "out_of_stock")
                # A discovery saved before the last shop was attached can still be present at the limit.
                offer_search.save(domain.store.db, domain.owner_id, entry_id, {
                    "status": "ready", "checked_shops": 1, "total_shops": 1,
                    "offers": [{"url": "https://www.ifantazie.cz/green/", "name": label,
                                "price": "725.00", "availability": "in_stock"}]}, now)
            fail_detail = False

            def respond(route):
                request = route.request.post_data_json
                if fail_detail and request["operation"] == "web.get":
                    route.fulfill(status=503, json={"code": "unavailable"})
                else:
                    route.fulfill(json=application.handle(request))

            page.route("**/api/command", respond)
            page.set_viewport_size({"width": 390, "height": 844})
            chosen = original if case in ("tie", "history") else alternative
            shop = "momenti.cz" if chosen == original else "fabini.cz"
            amount = "1 000" if case == "history" else "750"
            page.goto(origin + "/wishlist/")
            expect(page.locator(".item-meta a")).to_have_attribute("href", chosen)
            page.locator('.product-row [data-action="purchase"]').click()
            expect(page.locator("#field-price")).to_have_value("")
            expect(page.locator("#use-last-price")).to_contain_text(f"{amount} Kč z {shop}")
            page.keyboard.press("Escape")
            page.locator(".item-title").click()
            for direct in (False, True):
                if direct:
                    page.goto(origin + "/wishlist/items/" + entry_id)
                expect(page.locator("#offers-title")).to_be_visible()
                expect(page.locator(".detail-price strong")).to_have_text(f"{amount} Kč")
                expect(page.locator("#open-shop")).to_have_attribute("href", chosen)
                action = f"Otevřít {shop}" + ("" if case == "history" else " za 750 Kč")
                expect(page.locator("#open-shop")).to_have_accessible_name(action)
                expected_at = {"tie": original_at, "history": first_at}.get(case, stamp(now))
                expect(page.locator(".detail-quote time")).to_have_attribute("datetime", expected_at)
                if case == "history":
                    expect(page.locator(".detail-price small")).to_have_text("Poslední známá cena")
                    expect(page.locator(".watch-current")).to_contain_text("Zatím neověřena")
                expect(page.locator(".shop-difference")).to_have_count(1 if case == "cheaper" else 0)
                if case == "cheaper":
                    expect(page.locator(".shop-difference")).to_contain_text("250 Kč")
                    expect(page.locator(".shop-difference a")).to_have_attribute("href", original)
                    expect(page.locator(".detail-quote .price-change")).to_contain_text("Zlevnilo o 60 Kč")
                page.locator('.buying-actions [data-action="purchase"]').click()
                expect(page.locator("#field-price")).to_have_value("")
                expect(page.locator("#use-last-price")).to_contain_text(f"{amount} Kč z {shop}")
                page.locator("#use-last-price").click()
                expect(page.locator("#field-price")).to_have_value("1000,00" if case == "history" else "750,00")
                page.locator("#field-price").fill("712,50")
                expect(page.locator("#purchase-total")).to_contain_text("712,50")
                page.keyboard.press("Escape")
                page.get_by_role("button", name="Zahodit", exact=True).click()
            if case == "unavailable":
                # A successful list refresh must not mix a new quote with stale comparison rows.
                fail_detail = True
                page.get_by_role("button", name="Odebrat nabídku z fabini.cz").click()
                expect(page.locator("#retry-history")).to_be_visible()
                expect(page.locator("#open-shop")).to_have_attribute("href", original)
                expect(page.locator(".tracked-shops")).to_have_count(0)
                fail_detail = False
                page.locator("#retry-history").click()
                expect(page.locator(".watch-current")).to_contain_text("Zatím neověřena")
                expect(page.locator(".detail-price small")).to_have_text("Poslední známá cena")
            if case == "cheaper":
                expect(page.locator(".watch-current")).to_contain_text("750")
                expect(page.locator(".offer-search-results")).to_contain_text("725")
                expect(page.locator(".offer-search-results")).to_contain_text("Hledáno")
                expect(page.locator(".offer-search-results button")).to_have_count(0)
                for width, height in ((1440, 1000), (390, 844), (320, 720)):
                    page.set_viewport_size({"width": width, "height": height})
                    page.evaluate("window.scrollTo(0,0)")
                    jump = page.get_by_role("link", name="Obchody (6)")
                    bounds = jump.bounding_box()
                    assert bounds and bounds["y"] + bounds["height"] <= height, (width, bounds)
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                    page.screenshot(path=str(output / f"wishlist-six-shops-{width}.png"), animations="disabled")
                    jump.click()
                    expect(page.locator("#offers-title")).to_be_focused()
                    page.locator("#more-offers summary").click()
                    rows = page.locator(".tracked-shops .offer-row")
                    expect(rows).to_have_count(6)
                    expect(rows.nth(0)).to_contain_text("fabini.cz")
                    expect(rows.nth(1)).to_contain_text("kulina.cz")
                    expect(rows.nth(4)).to_contain_text("Původní obchod")
                    expect(rows.nth(5)).to_contain_text("Vyprodáno")
                    assert rows.nth(5).bounding_box()["y"] < page.locator("#price-history-title").bounding_box()["y"]
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                    audit(f"six-shops-{width}", page)
                    page.locator("#more-offers summary").click()
                page.locator('a[href="#price-watch-title"]').click()
                expect(page.locator("#price-watch-title")).to_be_focused()
        finally:
            page.close()
            domain.close()


def check_usual_price(context, origin, root, output, audit, errors):
    """A lasting discount stays visible, and an established price is not called a discount."""
    now = datetime.now(timezone.utc) - timedelta(days=30, hours=1)
    domain = Wishlist(root / "usual.sqlite3", bot_id="200001", owner_id="100001", web_enabled=True, clock=lambda: now)
    application, collection = WebApplication(domain), Collection(domain)
    page = context.new_page()
    page.on("pageerror", lambda error: errors.append(str(error)))
    # The longer name covers the narrow price column.
    series = {"lasting": ("Vitamin D3 v olivovém oleji 90 kapslí", lambda day: "239.00" if day < 20 else "191.00"),
              "settled": ("Toustovač se sendvičovými deskami", lambda day: "2599.00" if day < 10 else "2209.00"),
              "dearer": ("Multivitamín 60 tablet", lambda day: "299.00" if day < 28 else "419.00"),
              "soldout": ("Kreatin 300 g", lambda day: "100.00" if day % 3 else ("20.00", "out_of_stock")),
              "new": ("Ovesná kaše", lambda day: None if day < 26 else "499.00" if day < 29 else "450.00")}
    shops = dict(zip(series, ("www.momenti.cz", "www.fabini.cz", "www.kulina.cz", "www.datart.cz", "www.flamaro.cz"), strict=True))
    items = {}
    try:
        for day in range(31):
            for key, (label, price) in series.items():
                value = price(day)
                if value is None:
                    continue
                if key not in items:
                    items[key] = application.handle({
                        "protocol_version": 1, "operation": "web.add", "request_id": uuid4().hex,
                        "arguments": {"url": f"https://{shops[key]}/synthetic-{key}/", "details": {
                            "label": label, "category": "home", "purchase_mode": "recurring"}}})["entry_id"]
                original = {"191.00": "239.00", "2209.00": "2599.00", "450.00": "600.00"}.get(value)
                observe(collection, *(value if isinstance(value, tuple) else (value,)), original=original)
            now += timedelta(days=1)
        now -= timedelta(days=1)
        page.route("**/api/command", lambda route: route.fulfill(json=application.handle(route.request.post_data_json)))
        page.goto(origin + "/wishlist/")
        rows = {key: page.locator(".product-row", has_text=label) for key, (label, _) in series.items()}
        expect(rows["lasting"].locator(".price-change.drop")).to_have_text(re.compile("20 % pod obvyklou"))
        expect(rows["settled"].locator(".price-change")).to_have_count(0)
        expect(rows["settled"].locator(".product-price")).to_have_text(re.compile(r"^\s*2\s209\sKč\s*$"))
        expect(rows["dearer"].locator(".price-change.rise")).to_have_text(re.compile("40 % nad obvyklou"))
        expect(rows["soldout"].locator(".price-change")).to_have_count(0)
        expect(rows["soldout"].locator(".price.is-stale")).to_have_text(re.compile(r"^\d+\sKč$"))
        expect(rows["soldout"].locator(".product-price .subtext")).to_have_text("Vyprodáno")
        expect(rows["soldout"].locator(".stock")).to_have_count(0)
        expect(rows["new"].locator(".price-change.drop")).to_have_text(re.compile(r"Sleva 25 % z 600"))
        page.locator('[data-event="rise"]').click()
        expect(rows["dearer"].locator(".price-change.rise")).to_contain_text("120 Kč")
        page.locator('[data-event="rise"]').click()
        for width, height in ((1440, 900), (390, 844), (320, 760)):
            page.set_viewport_size({"width": width, "height": height})
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            page.screenshot(path=str(output / f"wishlist-usual-{width}.png"), animations="disabled")
            audit(f"usual-{width}", page)
        details = {"lasting": ("20 % pod obvyklou cenou 239", "Obvyklá cena za 90 dní 239"),
                   "settled": (None, "Obvyklá cena za 90 dní 2 209"),
                   "new": ("Zlevnilo o 49", "Obvyklou cenu určíme po 14 dnech")}
        for key, (signal, reference) in details.items():
            page.goto(origin + "/wishlist/items/" + items[key])
            expect(page.locator(".detail-reference")).to_contain_text(reference)
            if signal:
                expect(page.locator(".detail-quote .price-change").first).to_contain_text(signal)
            else:
                expect(page.locator(".detail-quote .price-change")).to_have_count(0)
            claim = page.locator(".detail-quote .shop-claim")
            expect(claim).to_contain_text(re.compile({"lasting": r"20 % z 239", "new": r"25 % z 600",
                                                      "settled": r"15 % z 2\s599.*Obvyklá cena je 2\s209"}[key]))
            page.screenshot(path=str(output / f"wishlist-usual-{key}.png"), animations="disabled")
        page.goto(origin + "/wishlist/items/" + items["soldout"])
        expect(page.locator(".history-stats")).to_contain_text("100")
        assert "20 Kč" not in page.locator(".history-stats").inner_text().replace("\u00a0", " ")

        async def discounted(payload, **_):
            current = date.today()
            lasting = payload["url"].endswith("d100000001.htm")
            return {"status": "ok", "reason": "structured_offer_candidate", "http_status": 200, "retry_after": 0,
                    **({"discount_code": "SYNTHETIC10"} if lasting else {}), "original_price": "269.00", "history": [
                        [(current - timedelta(days=days)).isoformat(), "269.00" if lasting and days > 4 else "202.00"]
                        for days in range(60, -1, -1)],
                    "offer": {"name": "Syntetické hlavice", "sku": "100000000", "price": "202.00", "currency": "CZK",
                              "availability": "in_stock", "conditions_verification": "not_verified"}}

        preview = PreviewServer(root / "discount.sock", ingress_uid=1000, fetcher=discounted, alza_history_enabled=True)
        preview.reserve_host = lambda host: preview.active_hosts.add(host) or True

        def command(route):
            body = route.request.post_data_json
            if body["operation"] == "web.preview":
                with ThreadPoolExecutor(1) as pool:
                    route.fulfill(json=pool.submit(asyncio.run, preview.respond(body)).result())
            else:
                route.fulfill(json=application.handle(body))

        page.unroute("**/api/command")
        page.route("**/api/command", command)
        page.goto(origin + "/wishlist/")
        page.locator("#add-button").click()
        for product, signals, claimed in (("100000000", 0, r"25 % z 269.*Obvyklá cena je 202"), ("100000001", 1, r"25 % z 269")):
            page.locator("#field-url").fill(f"https://www.alza.cz/synthetic-d{product}.htm")
            expect(page.locator("#product-preview")).to_have_attribute("data-state", "ready")
            expect(page.locator("#preview-product .shop-claim").last).to_contain_text(re.compile(claimed))
            expect(page.locator("#preview-product").get_by_text("Cena platí s kódem SYNTHETIC10.")).to_have_count(signals)
            expect(page.locator("#preview-product .price-change")).to_have_count(signals)
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            audit("preview-discount-" + product, page)
            page.screenshot(path=str(output / f"wishlist-preview-discount-{product}.png"), animations="disabled")

        # The longest accepted code must fit beside the price and in the list of shops.
        code = "SYNTHETIC" + "0" * 31
        coupon = {"status": "ok", "reason": "structured_offer_candidate", "http_status": 200, "retry_after": 0,
                  "discount_code": code, "history": [[date.today().isoformat(), "180.00"]],
                  "offer": {"name": "Syntetické hlavice", "sku": "100000002", "price": "180.00", "currency": "CZK",
                            "availability": "in_stock", "conditions_verification": "not_verified"}}
        now = datetime.now(timezone.utc)
        entry = application.handle({"protocol_version": 1, "operation": "web.get", "request_id": uuid4().hex,
                                    "arguments": {"entry_id": items["lasting"]}})["data"]["entry"]
        added = application.handle({"protocol_version": 1, "operation": "web.add_offer", "request_id": uuid4().hex, "arguments": {
            "entry_id": items["lasting"], "expected_version": entry["version"], "same_variant": True,
            "url": "https://www.alza.cz/synthetic-d100000002.htm",
            "initial": {"adapter": "alza-history-v1", "result": coupon}}})
        assert added["code"] == "ok", added
        for width, height in ((1440, 900), (390, 844), (320, 760)):
            page.set_viewport_size({"width": width, "height": height})
            page.goto(origin + "/wishlist/items/" + items["lasting"])
            expect(page.locator(".detail-quote")).to_contain_text(f"Cena platí s kódem {code}.")
            expect(page.locator(".offer-row", has_text="alza.cz")).to_contain_text(f"S kódem {code}")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            audit(f"discount-code-{width}", page)
            page.screenshot(path=str(output / f"wishlist-discount-code-{width}.png"), animations="disabled", full_page=True)
    finally:
        page.close()
        domain.close()


def fixture(path):
    domain = Wishlist(path, bot_id="200001", owner_id="100001", web_enabled=True)
    application = WebApplication(domain)
    today = domain.clock().astimezone(domain.zone).date()

    def call(operation, arguments):
        result = application.handle({"protocol_version": 1, "operation": "web." + operation,
                                     "request_id": uuid4().hex, "arguments": arguments})
        assert result["code"] == "ok", result
        return result

    now = domain.clock()
    check_at = now - timedelta(days=4)
    domain.clock = lambda: check_at
    kettle = call("add", {"url": "https://www.momenti.cz/synthetic-fixture/", "details": {
        "label": "Testovací konvice", "category": "home", "purchase_mode": "once"}})["data"]["entry"]
    collection = Collection(domain)
    price_watch = call("set_price_watch", {"entry_id": kettle["entry_id"], "expected_version": kettle["version"],
                                          "target_cents": 75000})
    kettle["version"] = price_watch["version"]

    for price, availability in (("1000.00", "in_stock"), ("750.00", "in_stock"), (None, "out_of_stock"), ("750.00", "in_stock")):
        observe(collection, price, availability)
        if availability == "out_of_stock":
            watch = call("set_restock_watch", {"entry_id": kettle["entry_id"], "expected_version": kettle["version"], "enabled": True})
            kettle["version"] = watch["version"]
        check_at += timedelta(days=1)
    check_at -= timedelta(days=1)
    watch = call("set_restock_watch", {"entry_id": kettle["entry_id"], "expected_version": kettle["version"], "enabled": False})
    kettle["version"] = watch["version"]
    price_watch = call("set_price_watch", {"entry_id": kettle["entry_id"], "expected_version": kettle["version"],
                                          "target_cents": None})
    kettle["version"] = price_watch["version"]
    call("add_offer", {"entry_id": kettle["entry_id"], "expected_version": kettle["version"],
                       "url": "https://www.fabini.cz/products/synthetic-alternative", "same_variant": True})
    observe(collection, "850.00")
    check_at = now - timedelta(hours=1)
    call("add", {"url": "https://www.fabini.cz/synthetic-fixture/", "details": {
        "label": "Testovací pánev", "category": "home", "purchase_mode": "once"}})
    observe(collection, "1250.00", image_url="https://www.fabini.cz/cdn/shop/files/synthetic.png")
    check_at = now
    entry = call("add", {"url": "https://shop.example.com/item", "details": {
        "label": "Testovací lampa", "category": "home", "purchase_mode": "recurring"}})["data"]["entry"]
    for price, quantity, date in (("800", 2, today.isoformat()), ("100", 1, today.isoformat()),
                                  ("100", 1, today.isoformat()), ("100", 1, (today.replace(day=1)-timedelta(days=1)).isoformat())):
        result = call("purchase", {"entry_id": entry["entry_id"], "expected_version": entry["version"],
                                  "unit_price": price, "quantity": quantity, "purchase_date": date})
        entry = result["data"]["entry"]
    db = domain.store.db
    db.execute("UPDATE purchases SET reference_price=100000 WHERE sequence=1")
    db.execute("UPDATE purchases SET unit_price=NULL WHERE sequence=3")
    call("update", {"entry_id": entry["entry_id"], "expected_version": entry["version"], "patch": {"category": "gifts"}})
    return domain, application


def check_font_startup(context, origin, output):
    for width, height, finish_in_time in ((1440, 1100, True), (390, 844, False)):
        page = context.new_page()
        page.set_viewport_size({"width": width, "height": height})
        clock = datetime.now(timezone.utc)
        page.clock.install(time=clock)
        page.clock.pause_at(clock + timedelta(seconds=10))
        held = []
        pattern = "**/general-sans.woff2"
        page.route(pattern, lambda route: held.append(route))

        def release_font():
            while held:
                held.pop().continue_()
            page.unroute(pattern)

        try:
            with page.expect_request(lambda request: request.url.endswith("/general-sans.woff2")):
                page.goto(origin + "/wishlist/", wait_until="domcontentloaded")
            startup = page.locator(".startup-skeleton").first
            heading = page.locator("#overview h1")
            add = page.locator("#add-button")
            expect(startup).to_be_visible()
            expect(heading).to_be_hidden()
            expect(add).to_be_hidden()
            expect(page.locator("#list-pending")).to_be_visible()
            expect(page.locator("#rows .item-title")).to_have_count(3)
            expect(page.locator("#rows .item-title").first).to_be_hidden()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            session = context.new_cdp_session(page)
            capture = session.send("Page.captureScreenshot", {"format": "png"})
            (output / f"wishlist-font-loading-{width}.png").write_bytes(b64decode(capture["data"]))
            session.detach()
            if finish_in_time:
                release_font()
            else:
                page.clock.run_for(1501)
            expect(startup).to_be_hidden()
            expect(heading).to_be_visible()
            expect(add).to_be_visible()
            expect(page.locator("html")).to_have_attribute("data-gambarino", "")
            if finish_in_time:
                expect(page.locator("html")).to_have_attribute("data-general-sans", "")
            else:
                geometry = """() => [...document.querySelectorAll('#overview h1, #add-button, #search')].map(node => {
                    const {fontFamily, fontSize} = getComputedStyle(node);
                    return [fontFamily, fontSize, node.getBoundingClientRect().toJSON()];
                })"""
                before = page.evaluate(geometry)
                release_font()
                page.clock.resume()
                page.wait_for_function("""() => [...document.fonts].some(face =>
                    face.family.includes('General Sans') && face.status === 'loaded')""")
                assert page.evaluate(geometry) == before
                assert page.locator("html").get_attribute("data-general-sans") is None
        finally:
            page.unroute_all(behavior="ignoreErrors")
            page.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chromium", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--axe", type=Path, help="Optionally run a local axe-core browser bundle")
    parser.add_argument("--fonts", type=Path, help="Optionally verify separately obtained owner webfonts")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="haven-statistics-browser-") as temporary:
        root = Path(temporary)
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-keyout", str(root / "key.pem"), "-out", str(root / "cert.pem"), "-subj", "/CN=localhost"],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        ready = Event()
        errors = []
        shared = {}

        def serve():
            domain = None
            try:
                domain, application = fixture(root / "synthetic.sqlite3")
                server = make_server("127.0.0.1", 0, lambda *_: [], handler_class=QuietHandler)
                origin = f"https://127.0.0.1:{server.server_port}"
                assets = ROOT
                if args.fonts:
                    assets = root / "wishlist"
                    shutil.copytree(ROOT, assets)
                    for name in ("gambarino.woff2", "general-sans.woff2"):
                        shutil.copyfile(args.fonts / name, assets / name)
                preview = PreviewServer(root / "preview.sock", ingress_uid=1000, fetcher=fixture_offer,
                                        category_endpoint={}, image_fetcher=fixture_image, catalog_fetcher=fixture_catalog)
                preview.category_for = fixture_category
                preview.query_for = fixture_discovery_query
                def transport(config, request):
                    response = application.handle(request)
                    if request["operation"] == "web.refresh" and response["committed"]:
                        collection = Collection(domain)
                        claim = collection.handle({"protocol_version": 1, "operation": "collection.claim", "claim_id": uuid4().hex})
                        failure = {"status": "failed", "reason": "network_failed", "http_status": None, "retry_after": 0}
                        completed = collection.handle({"protocol_version": 1, "operation": "collection.complete",
                                                       "job": claim["job"], "result": failure})
                        assert completed["code"] == "ok", completed
                    return response

                with patch("scripts.wishlist_web_gateway.ROOT", assets):
                    gateway = Application({"origin": origin, "owner_login": "owner@example.com", "preview": {}},
                                          transport=transport,
                                          preview_transport=lambda config, request, **_: asyncio.run(preview.respond(request)))

                def mounted(environ, start):
                    environ["HTTP_TAILSCALE_USER_LOGIN"] = "owner@example.com"
                    environ["PATH_INFO"] = environ["PATH_INFO"].removeprefix("/wishlist")
                    return gateway(environ, start)

                server.set_app(mounted)
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                context.load_cert_chain(root / "cert.pem", root / "key.pem")
                server.socket = context.wrap_socket(server.socket, server_side=True)
                shared.update(server=server, origin=origin)
                ready.set()
                server.serve_forever()
            except BaseException as error:
                errors.append(error)
                ready.set()
            finally:
                if domain:
                    domain.close()

        thread = Thread(target=serve, daemon=True)
        thread.start()
        assert ready.wait(15)
        if errors:
            raise errors[0]
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(executable_path=str(args.chromium), headless=True,
                                                     chromium_sandbox=True)
                try:
                    context = browser.new_context(ignore_https_errors=True, viewport={"width": 1440, "height": 1100})
                    context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(shared["origin"] + "/") else route.abort())
                    if args.fonts:
                        check_font_startup(context, shared["origin"], args.output)
                    page = context.new_page()
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    operations = []
                    def record(request):
                        if request.method == "POST" and request.url.endswith("/api/command"):
                            operations.append(request.post_data_json.get("operation"))
                    page.on("request", record)
                    a11y = {}
                    def audit(name, target=page):
                        if not args.axe:
                            return
                        # Contrast is only meaningful once a dialog has finished fading in.
                        target.evaluate("""() => Promise.all(document.getAnimations()
                          .filter(({effect}) => effect.getTiming().iterations !== Infinity)
                          .map(({finished}) => finished.catch(() => {})))""")
                        target.evaluate(args.axe.read_text())
                        report = target.evaluate("""async () => (await axe.run({
                          runOnly: {type: 'tag', values: ['wcag2a','wcag2aa','wcag21aa','wcag22aa']}
                        })).violations.map(({id, nodes}) => ({id, targets:nodes.map(node => node.target)}))""")
                        a11y[name] = report

                    check_offer_choice(context, shared["origin"], root, args.output, audit, errors)
                    check_usual_price(context, shared["origin"], root, args.output, audit, errors)
                    page.clock.install()
                    page.add_init_script("""(() => {
                        const request = window.fetch;
                        let held = 0;
                        window.fetch = async (url, options) => {
                            const response = await request(url, options);
                            const body = options?.body && JSON.parse(options.body);
                            if (body?.operation === 'web.list' && body.arguments.state === 'removed' && held++ < 2) {
                                return new Promise((resolve, reject) => {
                                    window.settleList = success => {
                                        delete window.settleList;
                                        if (success) resolve(response);
                                        else reject(new Error('Synthetic list failure'));
                                    };
                                });
                            }
                            return response;
                        };
                    })()""")
                    pending_images = []
                    page.route("**/api/image/i/**", lambda route: pending_images.append(route))
                    page.goto(shared["origin"] + "/wishlist/")
                    page.wait_for_function("() => Boolean(window.settleList)")
                    pending = page.locator("#list-pending")
                    expect(pending).to_be_visible()
                    expect(page.locator("#list-content")).to_have_attribute("aria-busy", "true")
                    expect(page.locator("#list-status")).to_have_text("Načítám wishlist…")
                    expect(page.locator("#rows .item-title")).to_have_count(0)
                    audit("list-loading")
                    skeleton_style = """node => {
                        const shape = getComputedStyle(node.querySelector('.skeleton-fill'));
                        const motion = getComputedStyle(node);
                        return [shape.backgroundColor, shape.borderRadius, motion.animationName, motion.animationDuration];
                    }"""
                    list_style = pending.locator(".skeleton").evaluate(skeleton_style)
                    page.screenshot(path=str(args.output / "wishlist-loading-desktop.png"), animations="disabled")
                    page.set_viewport_size({"width": 390, "height": 844})
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                    page.screenshot(path=str(args.output / "wishlist-loading-mobile.png"), animations="disabled")
                    page.set_viewport_size({"width": 1440, "height": 1100})
                    page.evaluate("window.settleList(false)")
                    expect(pending).not_to_be_visible()
                    expect(page.locator("#list-content")).to_have_attribute("aria-busy", "false")
                    expect(page.locator("#empty-title")).to_have_text("Přehled se nepodařilo načíst")
                    retry = page.get_by_role("button", name="Zkusit znovu", exact=True)
                    retry.focus()
                    page.keyboard.press("Enter")
                    expect(page.locator("#list-title")).to_be_focused()
                    expect(pending).to_be_visible()
                    page.wait_for_function("() => Boolean(window.settleList)")
                    with page.expect_request(lambda request: "/api/image/i/" in request.url):
                        page.evaluate("window.settleList(true)")
                    expect(pending).to_be_visible()
                    expect(page.locator("#list-content")).to_have_attribute("aria-busy", "true")
                    expect(page.locator("#rows .item-title").first).not_to_be_visible()
                    expect(page.locator("#rows img")).to_have_attribute("loading", "eager")
                    pending_images.pop().continue_()
                    page.unroute("**/api/image/i/**")
                    expect(pending).not_to_be_visible()
                    expect(page.locator("#list-content")).to_have_attribute("aria-busy", "false")
                    expect(page.locator("#visible-count")).to_have_text("3")
                    expect(page.locator(".topbar .brand")).to_have_text("Haven")
                    expect(page.locator(".topbar[data-startup-content]")).not_to_contain_text("Soukromý wishlist")
                    expect(page.locator("#purchase-statistics")).to_have_count(0)
                    expect(page.locator(".summary-card")).to_have_count(0)
                    expect(page.get_by_text("Znovu skladem")).to_be_visible()
                    expect(page.get_by_text("Zlevnilo o")).to_have_count(0)
                    page.locator('[data-event="drop"]').click()
                    expect(page.get_by_text("Zlevnilo o")).to_be_visible()
                    page.locator('[data-event="drop"]').click()
                    heading = page.locator(".group-heading").filter(has_text="Domácnost")
                    expect(heading).to_have_text("Domácnost")
                    if page.evaluate("CSS.supports('selector(details::details-content)')"):
                        heights = heading.evaluate("""async heading => {
                            const group = heading.parentElement;
                            const content = group.querySelector('.group-content');
                            const open = group.offsetHeight;
                            heading.click();
                            const transition = content.getAnimations().find(animation =>
                                animation.transitionProperty === 'grid-template-rows');
                            transition.pause();
                            await transition.ready;
                            transition.currentTime = transition.effect.getTiming().duration / 2;
                            const middle = group.offsetHeight;
                            transition.finish();
                            const closed = group.offsetHeight;
                            heading.click();
                            await Promise.all(group.getAnimations({subtree:true}).map(animation => animation.finished));
                            return {open, middle, closed};
                        }""")
                        assert heights["closed"] < heights["middle"] < heights["open"], heights
                    kettle_row = page.locator(".product-row").filter(has_text="Testovací konvice")
                    heading.focus()
                    page.keyboard.press("Space")
                    expect(kettle_row).to_be_hidden()
                    page.locator("#search").fill("Konvice")
                    expect(kettle_row).to_be_hidden()
                    heading.focus()
                    page.keyboard.press("Space")
                    expect(kettle_row).to_be_visible()
                    page.locator("#search").clear()
                    more = kettle_row.locator(".row-more")
                    more.focus()
                    page.keyboard.press("Enter")
                    edit = kettle_row.get_by_role("button", name="Upravit")
                    expect(edit).to_be_visible()
                    edit.focus()
                    page.keyboard.press("Escape")
                    expect(more).to_be_focused()
                    expect(edit).to_be_hidden()
                    more.click()
                    edit.click()
                    expect(page.locator("#editor")).to_be_visible()
                    page.keyboard.press("Escape")
                    expect(more).to_be_focused()
                    purchase = kettle_row.get_by_role("button", name="Zapsat nákup: Testovací konvice")
                    purchase.click()
                    expect(page.locator("#editor-title")).to_have_text("Zapsat nákup")
                    page.keyboard.press("Escape")
                    expect(purchase).to_be_focused()
                    expect(page.locator("#rows img")).to_have_count(1)
                    expect(page.locator("#rows .thumbnail.is-loading")).to_have_count(0)
                    assert page.locator("#rows img").evaluate("(img) => img.decode().then(() => img.naturalWidth)") == 1
                    for scenario, viewport in (
                        ("broken", {"width": 390, "height": 844}),
                        ("timeout", {"width": 390, "height": 844}),
                        ("below-fold", {"width": 390, "height": 300}),
                    ):
                        check = context.new_page()
                        check.set_viewport_size(viewport)
                        check.clock.install()
                        held_photos = []
                        if scenario == "below-fold":
                            check.add_init_script("HTMLImageElement.prototype.decode = () => new Promise(() => {});")
                        elif scenario == "broken":
                            check.route("**/api/image/i/**", lambda route: route.abort())
                        else:
                            check.route("**/api/image/i/**", lambda route: held_photos.append(route))
                        try:
                            if scenario == "below-fold":
                                check.goto(shared["origin"] + "/wishlist/", wait_until="domcontentloaded")
                            else:
                                with check.expect_request(lambda request: "/api/image/i/" in request.url):
                                    check.goto(shared["origin"] + "/wishlist/", wait_until="domcontentloaded")
                            photo = check.locator("#rows img")
                            skeleton = check.locator("#list-pending")
                            if scenario == "below-fold":
                                expect(photo).to_have_attribute("loading", "lazy")
                            if scenario == "timeout":
                                expect(skeleton).to_be_visible()
                                check.emulate_media(reduced_motion="reduce")
                                expect(skeleton.locator(".skeleton")).to_have_css("animation-name", "none")
                                check.clock.run_for(5001)
                            expect(skeleton).not_to_be_visible(timeout=1000)
                            expect(check.locator("#list-content")).to_have_attribute("aria-busy", "false")
                            if scenario == "broken":
                                expect(photo).to_have_count(0)
                                expect(check.locator("#rows .thumbnail:not(.is-loading)")).to_have_count(3)
                            if scenario == "timeout":
                                expect(check.locator("#rows .thumbnail.is-loading")).to_have_count(1)
                                held_photos.pop().continue_()
                                expect(check.locator("#rows .thumbnail.is-loading")).to_have_count(0)
                        finally:
                            check.unroute_all(behavior="ignoreErrors")
                            check.close()
                    sort = page.locator("#sort")
                    page.locator("#filter-category").focus()
                    page.keyboard.press("Tab")
                    expect(sort).to_be_focused()
                    assert sort.evaluate("(el) => getComputedStyle(el).outlineStyle") == "solid"
                    custom_select = page.evaluate(
                        "CSS.supports('appearance', 'base-select') && CSS.supports('selector(::picker(select))')"
                    )
                    if custom_select:
                        assert sort.evaluate("(el) => getComputedStyle(el).appearance") == "base-select"
                        page.keyboard.press("Space")
                        expect(sort).to_have_css("appearance", "base-select")
                        assert sort.evaluate("(el) => el.matches(':open')")
                        page.keyboard.press("Escape")
                        expect(sort).to_be_focused()
                        assert not sort.evaluate("(el) => el.matches(':open')")
                        page.keyboard.press("Space")
                        page.keyboard.press("End")
                        page.keyboard.press("Enter")
                        expect(sort).to_have_value("newest")
                        expect(page.locator(".item-title").first).to_have_text("Testovací pánev")
                        sort.select_option("recent")
                    page.emulate_media(reduced_motion="reduce")
                    assert page.locator("#add-button").evaluate("(el) => getComputedStyle(el).transitionDuration") == "0s, 0s, 0s"
                    page.emulate_media(reduced_motion="no-preference")
                    page.get_by_role("button", name="Zlevnění · 1").click()
                    expect(page.locator("#visible-count")).to_have_text("1")
                    page.locator("#reset-filters").click()
                    page.locator("#more-filters summary").click()
                    if page.evaluate("CSS.supports('selector(details::details-content)')"):
                        assert page.locator("#more-filters").evaluate(
                            "(el) => parseFloat(getComputedStyle(el, '::details-content').transitionDuration) > 0"
                        )
                    page.locator("#filter-stock").select_option("in_stock")
                    expect(page.locator("#visible-count")).to_have_text("2")
                    page.locator("#reset-filters").click()
                    page.locator("#more-filters summary").click()
                    page.locator("#sort").select_option("name")
                    expect(page.locator(".item-title").first).to_have_text("Testovací konvice")
                    page.locator("#sort").select_option("newest")
                    expect(page.locator(".item-title").first).to_have_text("Testovací pánev")
                    page.locator("#sort").select_option("recent")
                    page.locator("#filter-category").select_option(label="Domácnost")
                    expect(page.locator("#visible-count")).to_have_text("2")
                    page.locator("#filter-category").select_option(label="Dárky")
                    expect(page.locator("#visible-count")).to_have_text("1")
                    page.locator("#search").fill("nenalezeno")
                    expect(page.locator("#visible-count")).to_have_text("0")
                    page.locator("#reset-filters").click()
                    expect(page.locator("#visible-count")).to_have_text("3")
                    page.evaluate("document.activeElement.blur()")
                    if args.fonts:
                        assert page.evaluate("""async () => {
                            await document.fonts.ready;
                            const fonts = [...document.fonts].filter(font => font.status === 'loaded').map(font => font.family);
                            return fonts.includes('Gambarino') && fonts.some(name => name.includes('General Sans'));
                        }""")
                    for width, height in VIEWPORTS:
                        page.set_viewport_size({"width": width, "height": height})
                        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                        expect(page.locator("#purchase-statistics")).to_have_count(0)
                        if width in (320, 390):
                            price = page.locator(".product-price").first.bounding_box()
                            assert price and price["y"] + price["height"] < height, (width, height, price)
                        if width in (1440, 390):
                            audit(f"list-{width}")
                            page.screenshot(path=str(args.output / f"wishlist-{width}.png"), full_page=True)
                    kettle = page.get_by_role("link", name="Testovací konvice", exact=True)
                    page.locator("#search").fill("Konvice")
                    kettle.focus()
                    with page.expect_response(lambda response: response.request.method == "POST"
                                              and response.request.post_data_json.get("operation") == "web.list"
                                              and response.request.post_data_json["arguments"]["state"] == "removed"):
                        page.clock.fast_forward("00:31")
                    expect(kettle).to_be_focused()
                    page.keyboard.press("Enter")
                    expect(page.locator("svg.chart")).to_be_visible()
                    expect(page.locator("#detail-title")).to_be_focused()
                    detail_url = page.url
                    assert "/wishlist/items/wi_" in detail_url
                    direct = context.new_page()
                    direct.goto(detail_url)
                    expect(direct.locator("#detail-title")).to_have_text("Testovací konvice")
                    expect(direct.locator(".chart .price-series.average").first).to_be_visible()
                    expect(direct.locator("#overview")).to_be_hidden()
                    direct.close()
                    assert "web.find_offers" not in operations
                    find_offers = page.get_by_role("button", name="Najít další obchody")
                    find_offers.focus()
                    page.keyboard.press("Enter")
                    results = page.locator(".offer-search-results")
                    expect(results).to_contain_text("Nalezeno podle EAN")
                    expect(results).to_contain_text("725")
                    expect(results).to_contain_text("Hledáno")
                    expect(page.locator(".watch-current")).to_contain_text("750")
                    expect(page.locator("#open-shop")).to_have_attribute("href", "https://www.momenti.cz/synthetic-fixture/")
                    expect(find_offers).to_be_focused()
                    assert operations.count("web.find_offers") == 1
                    for width, height in ((1440, 1100), (390, 844), (320, 720)):
                        page.set_viewport_size({"width": width, "height": height})
                        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                        if width != 320:
                            page.get_by_role("region", name="Sledované obchody").screenshot(
                                path=str(args.output / f"wishlist-offer-discovery-{width}.png"))
                    audit("offer-discovery-mobile")
                    add_result = results.get_by_role("button", name="Přidat nabídku z ifantazie.cz")
                    # The search has just read this shop, which starts the two-second spacing.
                    page.wait_for_timeout(2100)
                    add_result.click()
                    expect(page.locator("#field-url")).to_have_value("https://www.ifantazie.cz/synthetic-discovery/")
                    confirmation = page.get_by_role("checkbox", name="Je to stejná varianta produktu.")
                    expect(confirmation).to_be_visible()
                    expect(confirmation).not_to_be_checked()
                    assert "web.add_offer" not in operations
                    page.keyboard.press("Escape")
                    expect(add_result).to_be_focused()
                    expect(page.locator("#open-shop")).to_have_class("button primary")
                    expect(page.locator(".detail-history")).to_contain_text("Dní s cenou")
                    page.get_by_role("button", name="Měsíc", exact=True).click()
                    expect(page.get_by_role("button", name="Měsíc", exact=True)).to_be_focused()
                    assert float(page.locator(".chart-axis span").first.evaluate("(el) => getComputedStyle(el).fontSize").removesuffix("px")) >= 12
                    expect(page.locator(".daily-table")).to_have_count(0)
                    expect(page.locator(".chart [data-chart-value*='2 obchody']").first).to_be_attached()
                    for width, height in ((1440,1100), (390,844), (320,720)):
                        page.set_viewport_size({"width": width, "height": height})
                        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                        if width != 320:
                            page.screenshot(path=str(args.output / f"wishlist-price-history-{width}.png"), full_page=True)
                    stock_watch = page.locator("#restock-watch-save")
                    limit = page.locator("#watch-price")
                    expect(stock_watch).to_have_text("Zapnout hlídání skladu")
                    limit.fill("625,50")
                    stock_watch.focus()
                    page.keyboard.press("Enter")
                    expect(stock_watch).to_have_text("Vypnout hlídání skladu")
                    expect(stock_watch).to_be_focused()
                    expect(limit).to_have_value("625,50")
                    expect(page.locator("#watch-stop")).to_have_count(0)
                    assert stock_watch.bounding_box()["height"] >= 44
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                    audit("restock-watch-mobile")
                    persisted = context.new_page()
                    persisted.goto(detail_url)
                    expect(persisted.locator("#restock-watch-save")).to_have_text("Vypnout hlídání skladu")
                    persisted.close()
                    stock_watch.click()
                    expect(stock_watch).to_have_text("Zapnout hlídání skladu")
                    expect(page.locator("#watch-stop")).to_have_count(0)
                    inbox_toggle = page.locator("#notifications-toggle")
                    inbox_panel = page.locator("#notifications-panel")
                    inbox_toggle.click()
                    expect(inbox_toggle).to_have_attribute("aria-expanded", "true")
                    expect(page.locator("#notifications-title")).to_be_focused()
                    page.keyboard.press("Escape")
                    expect(inbox_toggle).to_have_attribute("aria-expanded", "false")
                    expect(inbox_toggle).to_be_focused()
                    expect(inbox_panel).to_have_attribute("inert", "")
                    expect(inbox_panel).to_be_hidden()
                    inbox_toggle.click()
                    expect(inbox_panel.locator(".alert-row").filter(has_text="Cena klesla")).to_contain_text(
                        "Cena klesla o 250 Kč na 750 Kč.")
                    alert = inbox_panel.locator(".alert-row").filter(has_text="Znovu skladem")
                    expect(alert).to_contain_text("Znovu skladem na momenti.cz.")
                    alert.click()
                    expect(inbox_panel).to_be_hidden()
                    audit("detail-with-history")
                    page.locator("#history-info").click()
                    expect(page.locator("#info-dialog")).to_be_visible()
                    audit("history-help")
                    page.keyboard.press("Escape")
                    expect(page.locator("#history-info")).to_be_focused()
                    page.go_back()
                    expect(kettle).to_be_focused()
                    expect(page.locator("#search")).to_have_value("Konvice")
                    page.locator("#search").clear()
                    page.get_by_role("link", name="Testovací pánev", exact=True).click()
                    expect(page.locator(".chart [data-chart-value]")).to_have_count(1)
                    expect(page.locator(".history-stats")).to_contain_text("1 250")
                    expect(page.locator(".detail-history")).to_contain_text("Dní s cenou: 1")
                    page.screenshot(path=str(args.output / "wishlist-detail-mobile.png"), animations="disabled")
                    page.get_by_role("button", name="Upravit", exact=True).click()
                    page.locator('#editor textarea[name="note"]').fill("Syntetická poznámka.")
                    audit("edit")
                    page.locator("#editor-submit").click()
                    expect(page.locator("#editor")).not_to_be_visible()
                    expect(page.locator(".detail-note")).to_have_text("Syntetická poznámka.")
                    expect(page.locator("#toast")).to_be_visible()
                    remove = page.get_by_role("button", name="Odstranit položku", exact=True)
                    remove.focus()
                    assert remove.evaluate("""el => {
                        const b = el.getBoundingClientRect(), toast = document.querySelector('#toast').getBoundingClientRect();
                        return b.bottom <= toast.top || b.top >= toast.bottom || b.right <= toast.left || b.left >= toast.right;
                    }""")
                    page.keyboard.press("Escape")
                    expect(page.locator("#detail")).not_to_be_visible()
                    page.get_by_role("link", name="Testovací lampa", exact=True).click()
                    expect(page.locator(".purchase-card")).to_have_count(4)
                    page.get_by_role("link", name="Zpět na wishlist", exact=True).click()
                    page.get_by_role("button", name="Zapsat nákup: Testovací konvice").click()
                    price = page.locator("#field-price")
                    expect(price).to_have_value("")
                    page.locator("#use-last-price").click()
                    expect(price).to_have_value("750,00")
                    page.keyboard.press("Escape")
                    page.get_by_role("button", name="Zahodit", exact=True).click()
                    page.get_by_role("button", name="Zapsat nákup: Testovací lampa").click()
                    price.fill("nesmysl")
                    page.locator("#field-quantity").fill("0")
                    page.locator("#editor-submit").click()
                    expect(price).to_have_attribute("aria-invalid", "true")
                    expect(price).to_be_focused()
                    expect(page.locator("#field-error-quantity")).to_be_visible()
                    audit("purchase-invalid")
                    page.screenshot(path=str(args.output / "wishlist-purchase-error-mobile.png"), animations="disabled")
                    price.fill("300")
                    page.locator("#field-quantity").fill("1")
                    page.locator("#editor-submit").click()
                    expect(page.locator("#editor")).not_to_be_visible()
                    page.get_by_role("link", name="Testovací lampa", exact=True).click()
                    expect(page.locator(".purchase-card")).to_have_count(5)
                    last_purchase = page.locator(".purchase-card").first
                    last_purchase.get_by_role("button", name="Opravit", exact=True).click()
                    page.locator('#editor [name="price"]').fill("350")
                    page.locator("#editor-submit").click()
                    expect(page.locator("#editor")).not_to_be_visible()
                    expect(last_purchase).to_contain_text("350")
                    last_purchase.get_by_role("button", name="Stornovat nákup").click()
                    expect(page.get_by_role("button", name="Ponechat nákup")).to_be_focused()
                    audit("cancel-purchase")
                    page.keyboard.press("Escape")
                    expect(last_purchase).not_to_contain_text("Stornováno")
                    last_purchase.get_by_role("button", name="Stornovat nákup").click()
                    page.locator("#confirm-dialog").get_by_role("button", name="Stornovat nákup").click()
                    expect(last_purchase).to_contain_text("Stornováno")
                    page.keyboard.press("Escape")
                    kettle.click()
                    page.get_by_role("button", name="Odstranit položku", exact=True).click()
                    expect(page.locator("#toast-undo")).to_be_visible()
                    expect(page.locator("#visible-count")).to_have_text("2")
                    page.locator("#toast-undo").click()
                    expect(page.locator("#visible-count")).to_have_text("3")
                    page.locator("#add-button").click()
                    url = page.locator('#editor [name="url"]')
                    expect(url).to_be_focused()
                    expect(page.locator('#editor [name="name"]')).not_to_be_visible()
                    disclosure = page.locator(".extra-fields summary")
                    expect(disclosure).not_to_be_visible()
                    expect(page.locator("#editor-submit")).to_be_disabled()
                    expect(page.locator("#editor-submit")).not_to_be_visible()
                    audit("add-initial")
                    page.screenshot(path=str(args.output / "wishlist-add-mobile.png"), animations="disabled")
                    url.fill("http://shop.example.com/invalid")
                    page.clock.run_for(500)
                    expect(page.locator("#product-preview")).to_have_attribute("data-state", "invalid")
                    expect(url).to_have_attribute("aria-invalid", "true")
                    expect(url).to_be_focused()
                    url.fill("https://www.fabini.cz/products/unavailable")
                    expect(page.locator("#editor-submit")).to_be_disabled()
                    page.locator("#editor-form").evaluate("(form) => form.requestSubmit()")
                    page.clock.run_for(500)
                    expect(page.locator("#product-preview")).to_have_attribute("data-state", "unavailable")
                    expect(page.locator("#preview-action")).to_have_text("Zkusit znovu")
                    expect(page.locator("#add-category")).not_to_be_visible()
                    url.fill("https://www.intimissimi.com/cz/product/synthetic-preview")
                    page.clock.run_for(500)
                    expect(page.locator("#product-preview")).to_have_attribute("data-state", "ready")
                    expect(page.locator("#preview-product strong")).to_have_text("Testovací pánev, ø 26 cm")
                    expect(page.locator("#preview-product")).to_contain_text("Cena nezjištěna")
                    expect(page.locator("#category-announcement")).to_have_text("Návrh kategorie: Domácnost.")
                    assert page.locator("#preview-product img").evaluate("(img) => img.decode().then(() => img.naturalWidth)") == 1
                    expect(page.locator("#editor-submit")).to_have_text("Přidat položku")
                    assert "web.add" not in operations
                    expect(page.locator("#visible-count")).to_have_text("3")
                    audit("add-ready")
                    page.screenshot(path=str(args.output / "wishlist-product-preview-mobile.png"), animations="disabled")
                    if custom_select:
                        category = page.get_by_role("combobox", name="Kategorie").last
                        category.focus()
                        page.keyboard.press("Space")
                        assert category.evaluate("(el) => el.matches(':open')")
                        page.keyboard.press("Escape")
                        assert not category.evaluate("(el) => el.matches(':open')")
                        expect(category).to_be_focused()
                        expect(page.locator("#editor")).to_be_visible()
                    page.locator(".extra-fields summary").click()
                    if page.evaluate("CSS.supports('selector(details::details-content)')"):
                        assert page.locator(".extra-fields").evaluate(
                            "(el) => parseFloat(getComputedStyle(el, '::details-content').transitionDuration) > 0"
                        )
                    name = page.locator('#editor [name="name"]')
                    expect(name).to_have_value("Testovací pánev, ø 26 cm")
                    category = page.locator('#editor [name="category"]')
                    expect(category).to_have_value("Domácnost")
                    category.select_option("Dárky")
                    name.fill("Vlastní název položky")
                    page.mouse.click(4, 4)
                    expect(page.locator("#editor")).to_be_visible()
                    expect(page.locator("#discard-dialog")).not_to_be_visible()
                    expect(name).to_have_value("Vlastní název položky")
                    page.get_by_role("button", name="Zrušit", exact=True).click()
                    expect(page.get_by_role("button", name="Pokračovat v úpravách")).to_be_focused()
                    audit("discard-confirmation")
                    page.get_by_role("button", name="Pokračovat v úpravách").click()
                    expect(name).to_have_value("Vlastní název položky")
                    # Hold an older response open even after its request has finished
                    # to verify the UI guard independently of native fetch abortion.
                    page.evaluate("""() => {
                        const fetchNormally = window.fetch;
                        window.fetch = async (url, options) => {
                            const body = options?.body && JSON.parse(options.body);
                            if (body?.operation !== 'web.preview' || !body.arguments.url.endsWith('/stale-preview')) {
                                return fetchNormally(url, options);
                            }
                            const response = await fetchNormally(url, options);
                            return new Promise(resolve => {
                                window.releaseOldPreview = () => resolve(response);
                                document.documentElement.dataset.oldPreviewHeld = 'true';
                            });
                        };
                    }""")
                    url.fill("https://www.momenti.cz/stale-preview")
                    page.clock.run_for(500)
                    expect(page.locator("html")).to_have_attribute("data-old-preview-held", "true")
                    expect(page.locator("#product-preview")).to_have_attribute("data-state", "loading")
                    expect(page.locator("#editor-submit")).to_be_disabled()
                    page.keyboard.press("Enter")
                    page.locator("#editor-form").evaluate("(form) => form.requestSubmit()")
                    expect(page.locator("#editor")).to_be_visible()
                    assert "web.add" not in operations
                    url.fill("https://shop.example.com/new-synthetic-item")
                    page.clock.run_for(500)
                    expect(page.locator("#product-preview")).to_have_attribute("data-state", "unsupported")
                    page.evaluate("window.releaseOldPreview()")
                    page.clock.run_for(100)
                    expect(page.locator("#product-preview")).to_have_attribute("data-state", "unsupported")
                    # A link without a verified price or sold-out state cannot be saved.
                    expect(page.locator("#editor-submit")).to_be_disabled()
                    page.locator("#editor-form").evaluate("(form) => form.requestSubmit()")
                    assert "web.add" not in operations
                    url.fill("https://www.datart.cz/synthetic-own-name.html")
                    page.clock.run_for(500)
                    expect(page.locator("#product-preview")).to_have_attribute("data-state", "ready")
                    expect(name).to_have_value("Vlastní název položky")
                    expect(category).to_have_value("Dárky")
                    page.locator("#editor-submit").click()
                    expect(page.locator("#editor")).not_to_be_visible()
                    expect(page.locator("#detail")).to_be_visible()
                    expect(page.locator("#detail-content")).to_contain_text("Vyprodáno")
                    expect(page.locator("#detail-title")).to_have_text("Vlastní název položky")
                    expect(page.locator("#detail .detail-product .context-label")).to_contain_text("Dárky")
                    page.keyboard.press("Escape")
                    expect(page.locator("#visible-count")).to_have_text("4")
                    page.locator("#add-button").click()
                    url.fill("https://www.ifantazie.cz/synthetic-confirm")
                    page.clock.run_for(500)
                    expect(page.locator("#product-preview")).to_have_attribute("data-state", "ready")
                    assert operations.count("web.add") == 1
                    page.locator("#editor-submit").click()
                    expect(page.locator("#detail-title")).to_have_text("Rozpoznaný testovací produkt")
                    expect(page.locator(".detail-quote")).to_contain_text("640")
                    page.keyboard.press("Escape")
                    expect(page.locator("#visible-count")).to_have_text("5")
                    expect(page.locator(".product-row", has_text="Vlastní název položky").locator(".product-price .subtext")).to_have_text("Vyprodáno")
                    expect(page.locator(".product-row", has_text="Vlastní název položky").locator(".price")).to_have_count(0)
                    expect(page.locator(".product-row", has_text="Rozpoznaný testovací produkt").locator(".price-change")).to_have_text(
                        re.compile(r"Sleva 20 % z 800"))
                    page.locator("#add-button").click()
                    page.wait_for_timeout(2100)
                    url.fill("https://www.intimissimi.com/cz/product/synthetic-TOP100.html?dwvar_TOP100_Z_COL_INTU=123A")
                    page.clock.run_for(500)
                    expect(page.locator("#product-preview")).to_have_attribute("data-state", "choose_variant")
                    expect(page.locator("#preview-size")).to_be_visible()
                    expect(page.locator("#editor-submit")).to_be_disabled()
                    page.wait_for_timeout(2100)
                    page.locator("#preview-size").select_option(label="M")
                    expect(page.locator("#preview-skeleton")).to_be_visible()
                    page.clock.run_for(2100)
                    expect(page.locator("#product-preview")).to_have_attribute("data-state", "ready")
                    expect(url).to_have_value("https://www.intimissimi.com/cz/product/synthetic-TOP100+++123AM.html")
                    page.keyboard.press("Escape")
                    page.get_by_role("button", name="Zahodit", exact=True).click()
                    page.locator("#add-button").click()
                    page.evaluate("""() => {
                        const request = window.fetch;
                        window.fetch = async (url, options) => {
                            const response = await request(url, options);
                            const action = options?.body && JSON.parse(options.body);
                            if (action?.operation === 'web.preview' && action.arguments.url.endsWith('/skip-focus')) {
                                return new Promise(resolve => { window.finishPreview = () => resolve(response); });
                            }
                            if (action?.operation === 'web.preview_category') {
                                return new Promise(resolve => { window.finishCategory = () => resolve(response); });
                            }
                            return response;
                        };
                    }""")
                    # Previous checks may have previewed this shop within the server's two-second throttle.
                    page.wait_for_timeout(2100)
                    url.fill("https://www.momenti.cz/skip-focus")
                    page.clock.run_for(500)
                    expect(page.locator("#preview-action")).not_to_be_visible()
                    page.wait_for_function("() => Boolean(window.finishPreview)")
                    page.evaluate("window.finishPreview()")
                    page.wait_for_function("() => Boolean(window.finishCategory)")
                    expect(page.locator("#preview-skeleton")).to_be_visible()
                    assert page.locator("#preview-skeleton").evaluate(skeleton_style) == list_style
                    page.screenshot(path=str(args.output / "wishlist-preview-loading-mobile.png"), animations="disabled")
                    expect(page.locator("#preview-product")).not_to_be_visible()
                    expect(category).not_to_be_visible()
                    expect(page.locator("#editor-submit")).to_be_disabled()
                    page.locator("#editor-form").evaluate("(form) => form.requestSubmit()")
                    assert operations.count("web.add") == 2
                    page.evaluate("window.finishCategory()")
                    expect(page.locator("#preview-skeleton")).not_to_be_visible()
                    expect(page.locator("#product-preview")).to_have_attribute("data-state", "ready")
                    expect(category).to_have_value("Domácnost")
                    expect(page.locator("#editor-submit")).to_be_enabled()
                    category.select_option("Dárky")
                    expect(category).to_have_value("Dárky")
                    expect(page.locator("#category-status")).not_to_be_visible()
                    page.keyboard.press("Escape")
                    page.get_by_role("button", name="Zahodit", exact=True).click()
                    expect(page.locator("#editor")).not_to_be_visible()
                    kettle.click()
                    expect(page.locator("svg.chart")).to_be_visible()
                    page.get_by_role("button", name="Zkontrolovat původní cenu", exact=True).click()
                    expect(page.get_by_text("Čeká na další ověření ceny a dostupnosti.")).to_be_visible()
                    expect(page.locator(".detail-price small")).to_have_text("Poslední známá cena")
                    expect(page.locator("svg.chart")).to_be_visible()
                    page.locator("#more-offers summary").click()
                    expect(page.locator(".offer-price").first).to_be_visible()
                    expect(page.locator(".offer-price").first).to_contain_text(page.locator(".detail-quote time").inner_text())
                    page.clock.run_for(2100)
                    expect(page.locator('#detail-announcement')).to_contain_text("bez ověřené ceny")
                    expect(page.locator(".detail-quote .price-change")).to_have_count(0)
                    expect(page.locator(".product-signals .stock")).to_contain_text("Poslední stav")
                    page.keyboard.press("Escape")
                    expect(kettle_row.locator(".price-change")).to_have_count(0)
                    # The restored kettle has an automatic check pending. The pan
                    # still has a successful result when its manual check fails.
                    page.get_by_role("link", name="Testovací pánev", exact=True).click()
                    expect(page.locator(".detail-price small")).to_have_text("Aktuální cena")
                    page.get_by_role("button", name="Zkontrolovat cenu", exact=True).click()
                    expect(page.locator("#detail-announcement")).to_contain_text("bez ověřené ceny")
                    expect(page.locator(".detail-status.warning")).to_be_visible()
                    expect(page.get_by_text("Čeká na další ověření ceny a dostupnosti.")).not_to_be_visible()
                    expect(page.locator(".detail-price small")).to_have_text("Poslední známá cena")
                    expect(page.locator(".detail-price strong")).to_contain_text("1 250")
                    price_date = page.locator(".detail-quote time").inner_text()
                    assert price_date and price_date != "Zatím neověřeno"
                    expect(page.locator(".product-signals .stock")).to_contain_text("Poslední stav")
                    expect(page.locator(".watch-current")).to_contain_text("Zatím neověřena")
                    page.locator("#detail-title").evaluate("el => el.scrollIntoView()")
                    page.screenshot(path=str(args.output / "wishlist-failed-check.png"), animations="disabled")
                    page.keyboard.press("Escape")
                    pan_row = page.locator(".product-row").filter(has_text="Testovací pánev")
                    expect(pan_row.locator(".product-price")).to_contain_text(price_date)
                    expect(pan_row.locator(".item-title")).to_have_accessible_name(re.compile("Kontrola ceny se nepodařila"))
                    pan_row.screenshot(path=str(args.output / "wishlist-failed-row.png"), animations="disabled")
                    assert operations.count("web.add") == 2
                    assert "web.statistics" not in operations
                    assert not errors, errors
                    if a11y:
                        (args.output / "wishlist-axe.json").write_text(json.dumps(a11y, indent=2) + "\n")
                        assert not any(a11y.values()), a11y
                    (args.output / "wishlist-browser.json").write_text(json.dumps({
                        "result": "passed", "scope": "synthetic local HTTPS; no pilot or shop access",
                        "revision": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
                        "dirty": bool(subprocess.check_output(["git", "status", "--porcelain"], text=True).strip()),
                        "browser": browser.version, "viewports": [width for width, _ in VIEWPORTS],
                        "same_origin_fonts": bool(args.fonts),
                        "stable_startup_with_delayed_fonts": bool(args.fonts),
                        "checks": ["matched shop link, amount, time and purchase form via list and direct URL",
                                   "tie, unavailable original, historical price, six shops and unconfirmed EAN result",
                                   "list and visible photos reveal together", "failed, slow and offscreen photos",
                                   "shared skeleton styling and reduced motion",
                                   "purchase summaries absent", "no automatic aggregate requests", "list filters",
                                   "search and empty result", "purchase history retained", "purchase recording",
                                   "price and stock changes", "sorting", "responsive rows", "keyboard focus",
                                   "informative and single-price histories", "pre-save preview and manual fallback",
                                   "unavailable, partial and superseded previews", "no page errors"]}, indent=2) + "\n")
                    context.close()
                finally:
                    browser.close()
        finally:
            shared["server"].shutdown()
            shared["server"].server_close()
            thread.join(timeout=5)
    print("Synthetic desktop/mobile wishlist acceptance passed.")


if __name__ == "__main__":
    main()
