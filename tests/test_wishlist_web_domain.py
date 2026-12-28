"""Shared web/Telegram state, monetary history, replay and migration boundaries."""

from datetime import UTC, datetime, timedelta
from io import BytesIO
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4
from urllib.error import HTTPError

from scripts.wishlist_collection import Collection, validate_result
from scripts.wishlist_extract import amount
from scripts.wishlist_fetch import offer_result
from scripts.wishlist_domain import Wishlist, stamp
from scripts.backup_runtime import PauseJournal
from scripts.wishlist_operations import WEB_UPGRADE_UNITS
from scripts.wishlist_notify import deliver_once
from scripts.wishlist_offer_search import CATALOG_ROUNDS, CATALOGS
from scripts.wishlist_price_watch import telegram_request
from scripts.wishlist_service import Server
from scripts.wishlist_collector import request as socket_request
from scripts.wishlist_telegram import TelegramApplication
from scripts.wishlist_web_domain import WebApplication, WebServer
from scripts.wishlist_store import MIGRATIONS

OWNER, BOT = "100001", "200001"


class WebDomainTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="haven-w6-")
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / "state.sqlite3"
        self.now = datetime(2026, 11, 18, 12, tzinfo=UTC)
        self.domain = Wishlist(self.path, bot_id=BOT, owner_id=OWNER, web_enabled=True, clock=lambda: self.now)
        self.addCleanup(lambda: self.domain.close())
        self.application = WebApplication(self.domain)

    def call(self, operation, args, request_id=None):
        return self.application.handle({"protocol_version": 1, "operation": "web." + operation,
                                        "arguments": args, "request_id": request_id or uuid4().hex})

    def add(self, mode="once"):
        result = self.call("add", {"url": "https://www.momenti.cz/synthetic-product/", "details": {"purchase_mode": mode, "category": "home"}})
        self.assertEqual(result["code"], "ok", result)
        return result["data"]["entry"]

    def change(self, operation, entry, **extra):
        return self.call(operation, {"entry_id": entry["entry_id"], "expected_version": entry["version"], **extra})

    def get(self, entry):
        return self.call("get", {"entry_id": entry["entry_id"]})["data"]["entry"]

    def observe(self, price="1000.00", availability="in_stock", *, failed=False, gtin=None, original=None):
        collection = Collection(self.domain)
        admitted = collection.handle({"protocol_version": 1, "operation": "collection.claim", "claim_id": uuid4().hex})
        self.assertEqual(admitted["code"], "ok", admitted)
        result = {"status": "ok", "reason": "structured_offer_candidate" if price else "source_out_of_stock",
                  "http_status": 200, "retry_after": 0, "offer": {"name": "Synthetic product", "sku": "SYNTHETIC-1",
                  "price": price, "currency": "CZK" if price else None, "availability": availability, "conditions_verification": "not_verified"}}
        if failed:
            result = {"status": "failed", "reason": "network_failed", "http_status": None, "retry_after": 0}
        if gtin:
            result["gtin"] = gtin
        if original:
            result["original_price"] = original
        self.assertEqual(collection.handle({"protocol_version": 1, "operation": "collection.complete",
                                            "job": admitted["job"], "result": result})["code"], "ok")
        return admitted["job"]["offer_id"]

    def previewed(self, price="640.00", **extra):
        return {"adapter": "momenti-microdata-v1", "result": {
            "status": "ok", "reason": "structured_offer_candidate" if price else "source_out_of_stock",
            "http_status": 200, "retry_after": 0, "offer": {
                "name": "Synthetic", "sku": "1", "price": price, "currency": "CZK" if price else None,
                "availability": "in_stock" if price else "out_of_stock", "conditions_verification": "not_verified"}, **extra}}

    def test_added_item_starts_with_the_previewed_price_or_is_refused(self):
        self.add()
        # The collector may hold its single lease on another item at that moment.
        Collection(self.domain).handle({"protocol_version": 1, "operation": "collection.claim", "claim_id": uuid4().hex})
        args, request_id = {"url": "https://www.momenti.cz/second/"}, uuid4().hex
        refused = self.call("add", args | {"initial": None}, request_id)
        self.assertEqual((refused["code"], refused["committed"]), ("price_required", False))
        for bad in (self.previewed() | {"adapter": "shopify-storefront-v1"}, self.previewed("0.00"), {"adapter": None},
                    {"adapter": "momenti-microdata-v1", "result": {"status": "failed", "reason": "network_failed",
                                                                 "http_status": None, "retry_after": 0}}):
            self.assertEqual(self.call("add", args | {"initial": bad})["code"], "invalid_request")
        self.assertEqual(self.domain.store.db.execute("SELECT count(*) FROM entries").fetchone()[0], 1)
        added = self.call("add", args | {"initial": self.previewed(original_price="800.00")}, request_id)
        self.assertEqual(added["code"], "ok", added)
        entry = added["data"]["entry"]
        offer = self.get(entry)["offers"][0]
        self.assertEqual((entry["collection_status"], offer["current_price_cents"], offer["original_price_cents"]),
                         ("ok", 64000, 80000))
        self.assertEqual(datetime.fromisoformat(entry["next_collection_at"]), self.now + timedelta(days=1))
        # A lost response is repeated without the short-lived result.
        self.assertEqual(self.call("add", args | {"initial": None}, request_id), added)
        soldout = self.call("add", {"url": "https://www.momenti.cz/third/", "initial": self.previewed(None)})["data"]["entry"]
        offer = self.get(soldout)["offers"][0]
        self.assertEqual((offer["availability"], offer["status"], offer["current_price_cents"]), ("out_of_stock", "ok", None))
        self.assertEqual(self.domain.store.db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_a_verified_offer_makes_its_unlisted_shopify_shop_collectable(self):
        def claim():
            return Collection(self.domain).handle({"protocol_version": 1, "operation": "collection.claim", "claim_id": uuid4().hex})

        entry = self.add()
        self.observe("700.00")
        shopify = self.previewed("600.00") | {"adapter": "shopify-storefront-v1"}
        args = {"entry_id": entry["entry_id"], "expected_version": entry["version"], "same_variant": True,
                "url": "https://shop.example.com/products/synthetic?variant=1"}
        for refused, code in (({}, "offer_unsupported"), ({"initial": self.previewed()}, "offer_unsupported"),
                              ({"initial": shopify | {"result": self.previewed("0.00")["result"]}}, "invalid_request")):
            self.assertEqual(self.call("add_offer", args | refused)["code"], code)
        self.assertEqual(self.domain.store.db.execute("SELECT count(*) FROM metadata WHERE key LIKE 'shopify_shop:%'").fetchone()[0], 0)
        self.assertEqual(self.call("add_offer", args | {"initial": shopify})["code"], "ok")
        added = self.call("add", {"url": "https://other.example.com/products/synthetic?variant=1", "initial": shopify})
        self.assertEqual(added["data"]["entry"]["collection_status"], "ok")
        self.assertEqual([row[0] for row in self.domain.store.db.execute("SELECT key FROM metadata WHERE key LIKE 'shopify_shop:%' ORDER BY key")],
                         ["shopify_shop:other.example.com", "shopify_shop:shop.example.com"])
        self.now += timedelta(days=1, minutes=1)
        jobs = {}
        while (job := claim())["code"] == "ok":
            jobs[job["url"]] = job["job"]["adapter"]
            self.assertEqual(Collection(self.domain).handle({"protocol_version": 1, "operation": "collection.complete", "job": job["job"],
                "result": {"status": "failed", "reason": "network_failed", "http_status": None, "retry_after": 0}})["code"], "ok")
        self.assertEqual(jobs, {"https://www.momenti.cz/synthetic-product/": "momenti-microdata-v1",
                                args["url"]: "shopify-storefront-v1",
                                "https://other.example.com/products/synthetic?variant=1": "shopify-storefront-v1"})

    def test_alternative_and_alza_history_are_saved_with_the_offer(self):
        entry = self.add()
        self.observe("700.00")
        today = self.now.date()
        history = [[(today - timedelta(days=days)).isoformat(), "269.00" if days > 4 else "202.00"] for days in range(20, -1, -1)]
        result = self.previewed("202.00", history=history, original_price="269.00")["result"]
        result["offer"].update(sku="100000000", availability="in_stock")
        added = self.change("add_offer", entry, url="https://www.alza.cz/synthetic-d100000000.htm", same_variant=True,
                            initial={"adapter": "alza-history-v1", "result": result})
        self.assertEqual(added["code"], "ok", added)
        current = self.get(entry)
        offer = next(offer for offer in current["offers"] if offer["id"] == added["data"]["offer_id"])
        self.assertEqual((offer["current_price_cents"], offer["original_price_cents"]), (20200, 26900))
        self.assertEqual((current["overview_offer"]["usual_price_cents"], current["overview_offer"]["usual_days"]), (26900, 21))

    def test_alza_discount_code_lasts_only_while_the_current_price_needs_it(self):
        result = self.previewed("202.00", history=[[self.now.date().isoformat(), "202.00"]], discount_code="SYNTHETIC10")["result"]
        result["offer"]["sku"] = "100000000"
        entry = self.call("add", {"url": "https://www.alza.cz/synthetic-d100000000.htm",
                                  "initial": {"adapter": "alza-history-v1", "result": result}})["data"]["entry"]
        shown = self.get(entry)
        self.assertEqual((shown["offers"][0]["discount_code"], shown["overview_offer"]["discount_code"]), ("SYNTHETIC10",) * 2)
        collection = Collection(self.domain, alza_history_enabled=True)

        def check(result):
            self.now += timedelta(days=1, minutes=1)
            job = collection.handle({"protocol_version": 1, "operation": "collection.claim", "claim_id": uuid4().hex})["job"]
            self.assertEqual(collection.handle({"protocol_version": 1, "operation": "collection.complete",
                                                "job": job, "result": result})["code"], "ok")
            shown = self.get(entry)
            return shown["offers"][0]["current_price_cents"], shown["overview_offer"]["discount_code"]

        self.assertEqual(check({"status": "failed", "reason": "network_failed", "http_status": None, "retry_after": 0}), (None, None))
        regular = {key: value for key, value in result.items() if key != "discount_code"}
        regular |= {"offer": result["offer"] | {"price": "269.00"},
                    "history": [[(self.now + timedelta(days=1, minutes=1)).date().isoformat(), "269.00"]]}
        self.assertEqual(check(regular), (26900, None))
        without_history = {key: value for key, value in result.items() if key != "history"}
        for bad in (result | {"discount_code": "<b>"}, result | {"discount_code": None}, without_history):
            with self.assertRaisesRegex(ValueError, "collection_discount_code"):
                validate_result(bad)

    def test_duplicates_require_verified_gtin_and_an_unattached_shop(self):
        entry = self.add()
        details = {"url": "https://www.ifantazie.cz/synthetic/", "gtin": "5711173337859"}
        self.assertEqual(self.call("duplicate_offer", details)["data"]["entries"], [])
        self.observe(gtin=details["gtin"])
        self.assertEqual(self.call("duplicate_offer", details | {"gtin": "5711173337858"})["code"], "invalid_request")
        self.assertEqual(self.call("duplicate_offer", details | {"url": entry["url"]})["data"]["entries"], [])
        result = self.call("duplicate_offer", details | {"gtin": "05711173337859"})["data"]["entries"]
        self.assertEqual([match["entry_id"] for match in result], [entry["entry_id"]])
        self.assertTrue(self.change("add_offer", entry, url=details["url"], same_variant=True)["committed"])
        self.assertEqual(self.call("duplicate_offer", details)["data"]["entries"], [])
        self.assertTrue(self.change("remove", self.get(entry))["committed"])
        other_shop = details | {"url": "https://www.fabini.cz/products/synthetic"}
        self.assertEqual(self.call("duplicate_offer", other_shop)["data"]["entries"], [])

    def test_background_search_replays_intake_and_preserves_suggestions_across_restart(self):
        args = {"url": "https://www.momenti.cz/synthetic/"}
        request_id = uuid4().hex
        added = self.call("add", args, request_id)
        self.assertEqual(self.call("add", args, request_id), added)
        entry = added["data"]["entry"]
        self.assertEqual(self.get(entry)["automatic_offers"], {"status": "queued"})
        self.assertEqual(self.call("claim_offer_search", {})["code"], "idle")
        self.observe()
        job = self.call("claim_offer_search", {})["data"]
        self.assertEqual(job["entry_id"], entry["entry_id"])
        self.assertEqual(job["source"], args | {"sku": "SYNTHETIC-1", "existing_shops": ["www.momenti.cz"]})
        self.assertEqual(self.call("claim_offer_search", {})["code"], "idle")
        match = {"url": "https://www.ifantazie.cz/synthetic/", "name": "Synthetic", "price": "250.00",
                 "availability": "in_stock"}
        result = {"status": "ready", "offers": [match], "checked_shops": 2, "total_shops": 8}
        finish = {key: job[key] for key in ("entry_id", "token")} | {"result": result}
        wrong_shop = finish | {"result": result | {"offers": [match | {"url": args["url"]}]}}
        self.assertEqual(self.call("finish_offer_search", wrong_shop)["code"], "invalid_request")
        self.assertEqual(self.call("finish_offer_search", finish)["code"], "ok")
        self.assertEqual(self.call("finish_offer_search", finish)["code"], "stale")
        self.domain.close()
        self.domain = Wishlist(self.path, bot_id=BOT, owner_id=OWNER, web_enabled=True, clock=lambda: self.now)
        self.application = WebApplication(self.domain)
        restored = self.get(entry)
        self.assertEqual(restored["automatic_offers"]["offers"], [match])
        self.assertEqual(len(restored["offers"]), 1)

    def test_slow_background_search_can_be_reclaimed_and_cannot_overwrite_a_newer_entry(self):
        entry = self.add()
        self.now += timedelta(seconds=31)
        first = self.call("claim_offer_search", {})["data"]
        self.now += timedelta(seconds=61)
        second = self.call("claim_offer_search", {})["data"]
        result = {"status": "ready", "offers": [], "checked_shops": 4, "total_shops": 8}
        args = {"entry_id": entry["entry_id"], "token": first["token"], "result": result}
        self.assertEqual(self.call("finish_offer_search", args)["code"], "stale")
        self.assertTrue(self.change("update", entry, patch={"label": "Updated"})["committed"])
        self.assertEqual(self.call("finish_offer_search", args | {"token": second["token"]})["code"], "ok")
        self.assertEqual(self.get(entry)["automatic_offers"], {"status": "queued"})
        self.assertEqual(self.call("claim_offer_search", {})["code"], "idle")
        self.now += timedelta(minutes=2)
        third = self.call("claim_offer_search", {})["data"]
        self.assertTrue(self.change("remove", self.get(entry))["committed"])
        self.assertEqual(self.call("finish_offer_search", args | {"token": third["token"]})["code"], "stale")
        self.assertNotIn("automatic_offers", self.get(entry))

    def test_potten_catalog_rollout_requeues_saved_barcodes_once(self):
        entry = self.add()
        self.observe(gtin="0000000000017")
        db = self.domain.store.db
        db.execute("INSERT INTO metadata VALUES (?, ?)", ("offer_search:catalog:www.kulina.cz:" + OWNER, "done"))
        db.execute("UPDATE offer_search_jobs SET result=?, attempts=3 WHERE entry_id=?",
                   ('{"status":"ready","offers":[],"checked_shops":3,"total_shops":3}', entry["entry_id"]))
        job = self.call("claim_offer_search", {})["data"]
        self.assertEqual(job["entry_id"], entry["entry_id"])
        self.assertEqual(db.execute("SELECT attempts FROM offer_search_jobs WHERE entry_id=?",
                                    (entry["entry_id"],)).fetchone()[0], 1)
        found = {"url": "https://www.pottenpannen.cz/p/synthetic", "name": "Synthetic", "price": "249.00",
                 "availability": "in_stock"}
        result = {"status": "ready", "offers": [found], "checked_shops": 5, "total_shops": 8}
        self.assertEqual(self.call("finish_offer_search", {"entry_id": job["entry_id"], "token": job["token"],
                                                            "result": result})["code"], "ok")
        self.assertEqual(self.call("claim_offer_search", {})["code"], "idle")
        current = self.get(entry)
        self.assertEqual(current["automatic_offers"]["offers"], [found])
        self.assertEqual(len(current["offers"]), 1)

    def test_datart_rollout_requeues_both_saved_matches_and_existing_datart_links_once(self):
        self.check_catalog_rollout("www.datart.cz")

    def test_flamaro_rollout_requeues_both_saved_matches_and_existing_flamaro_links_once(self):
        self.check_catalog_rollout("www.flamaro.cz")

    def test_magnum_rollout_requeues_both_saved_matches_and_existing_magnum_links_once(self):
        self.check_catalog_rollout("www.magnumhome.cz")

    def test_delonghi_links_search_other_shops_once_without_being_searched(self):
        self.assertNotIn("www.delonghi.com", CATALOGS)
        other = self.add()
        self.observe(gtin="0000000000017")
        url = "https://www.delonghi.com/cs-cz/p/synthetic/TEST1.B.html?pid=0100000001"
        entry = self.call("add", {"url": url})["data"]["entry"]
        db = self.domain.store.db
        for shop in ("www.kulina.cz", "www.pottenpannen.cz", "www.datart.cz", "www.flamaro.cz", "www.magnumhome.cz",
                     "roborock.cz"):
            db.execute("INSERT INTO metadata VALUES (?, ?)",
                       ("offer_search:catalog:" + shop + ":" + CATALOG_ROUNDS.get(shop, "") + OWNER, "done"))
        db.execute("DELETE FROM offer_search_jobs WHERE entry_id=?", (entry["entry_id"],))
        db.execute("UPDATE offer_search_jobs SET result=? WHERE entry_id=?",
                   ('{"status":"ready","offers":[],"checked_shops":5,"total_shops":5}', other["entry_id"]))
        self.now += timedelta(seconds=31)
        job = self.call("claim_offer_search", {})["data"]
        self.assertEqual(job["source"]["url"], url)
        self.assertEqual(self.call("finish_offer_search", {"entry_id": job["entry_id"], "token": job["token"],
                                                            "result": {"status": "no_identity"}})["code"], "ok")
        self.assertEqual(self.call("claim_offer_search", {})["code"], "idle")

    def check_catalog_rollout(self, catalog):
        other = self.add()
        self.observe(gtin="0000000000017")
        catalog_url = f"https://{catalog}/synthetic-black" + ("" if catalog == "www.magnumhome.cz" else ".html")
        entry = self.call("add", {"url": catalog_url})["data"]["entry"]
        db = self.domain.store.db
        for shop in {"www.kulina.cz", "www.pottenpannen.cz", "www.datart.cz", "www.flamaro.cz",
                     "www.magnumhome.cz"} - {catalog}:
            marker = "offer_search:catalog:" + shop + ":" + CATALOG_ROUNDS.get(shop, "")
            db.execute("INSERT INTO metadata VALUES (?, ?)", (marker + OWNER, "done"))
        if catalog in CATALOG_ROUNDS:
            # A marker left by the earlier round must not block the repeated one.
            db.execute("INSERT INTO metadata VALUES (?, ?)", ("offer_search:catalog:" + catalog + ":" + OWNER, "done"))
        db.execute("DELETE FROM offer_search_jobs WHERE entry_id=?", (entry["entry_id"],))
        db.execute("UPDATE offer_search_jobs SET result=?, attempts=3 WHERE entry_id=?",
                   ('{"status":"ready","offers":[],"checked_shops":5,"total_shops":5}', other["entry_id"]))
        self.now += timedelta(seconds=31)
        saved = list(map(tuple, db.execute("SELECT offer_id, next_collection_at FROM offers ORDER BY offer_id")))
        match = {"url": catalog_url, "name": "Synthetic", "price": "249.90", "availability": "in_stock"}
        job = self.call("claim_offer_search", {})["data"]
        self.assertEqual(job["entry_id"], other["entry_id"])
        result = {"status": "ready", "offers": [match], "checked_shops": 1, "total_shops": 8}
        self.assertEqual(self.call("finish_offer_search", {"entry_id": job["entry_id"], "token": job["token"],
                                                            "result": result})["code"], "ok")
        self.assertEqual(self.get(other)["automatic_offers"]["offers"], [match])
        self.assertEqual(len(self.get(other)["offers"]), 1)
        job = self.call("claim_offer_search", {})["data"]
        self.assertEqual(job["source"]["url"], catalog_url)
        self.assertEqual(self.call("finish_offer_search", {"entry_id": job["entry_id"], "token": job["token"],
                                                            "result": {"status": "no_identity"}})["code"], "ok")
        self.assertEqual(self.call("claim_offer_search", {})["code"], "idle")
        self.assertEqual(list(map(tuple, db.execute("SELECT offer_id, next_collection_at FROM offers ORDER BY offer_id"))),
                         saved)

    def test_price_watch_crosses_once_and_rearms_only_after_verified_rebound(self):
        entry = self.add()
        self.assertIsNone(self.get(entry)["price_watch_target_cents"])
        self.assertEqual(self.change("set_price_watch", entry, target_cents=True)["code"], "invalid_request")
        self.assertTrue(self.change("set_price_watch", entry, target_cents=90000)["committed"])
        self.assertEqual(self.change("set_price_watch", entry, target_cents=80000)["code"], "conflict")
        self.assertEqual(self.get(entry)["price_watch_target_cents"], 90000)
        self.observe("1000.00")
        self.now += timedelta(seconds=1)
        self.assertTrue(self.change("add_offer", self.get(entry), url="https://www.fabini.cz/products/synthetic",
                                    same_variant=True)["committed"])
        self.observe("850.00")
        first = self.call("notifications", {})["data"]
        self.assertEqual(first["unread"], 1)
        self.assertEqual((first["alerts"][0]["price_cents"], first["alerts"][0]["shop"]), (85000, "www.fabini.cz"))
        self.assertIsNone(first["alerts"][0]["previous_price_cents"])
        alert_id = first["alerts"][0]["id"]
        self.assertEqual(self.call("read_notification", {"id": alert_id})["code"], "ok")
        self.assertEqual(self.call("read_notification", {"id": alert_id})["code"], "ok")
        self.assertEqual(self.call("notifications", {})["data"]["unread"], 0)
        self.assertTrue(self.call("notifications", {})["data"]["alerts"][0]["read_at"])
        for pair in (("950.00", "850.00"), (None, "950.00"), ("875.00", "950.00")):
            self.now += timedelta(days=1)
            for price in pair:
                self.observe(price, failed=price is None)
                self.now += timedelta(seconds=1)
            self.assertEqual(len(self.call("notifications", {})["data"]["alerts"]), 1)
        self.now += timedelta(days=1)
        self.observe("901.00")
        self.now += timedelta(seconds=1)
        self.observe("950.00")
        self.assertEqual(len(self.call("notifications", {})["data"]["alerts"]), 1)
        self.now += timedelta(days=1)
        self.observe("899.99")
        self.observe("850.00")
        later = self.call("notifications", {})["data"]
        self.assertEqual([row["price_cents"] for row in later["alerts"]], [89999, 85000])
        self.assertEqual(later["alerts"][0]["previous_price_cents"], 90100)
        self.assertEqual(later["unread"], 1)
        self.assertEqual(self.call("notifications", {"before": later["alerts"][0]["id"]})["data"]["alerts"][0]["id"], alert_id)
        self.assertTrue(self.change("set_price_watch", self.get(entry), target_cents=None)["committed"])
        self.now += timedelta(days=1)
        self.observe("500.00")
        self.observe("500.00")
        self.assertEqual(len(self.call("notifications", {})["data"]["alerts"]), 2)

    def test_exact_target_alerts_once_until_price_rises_above_it(self):
        entry = self.add()
        self.change("set_price_watch", entry, target_cents=90000)
        for price in ("1000.00", "900.00", "900.00", "899.00", "900.00", "901.00", "900.00"):
            self.observe(price)
            self.now += timedelta(days=1)
        alerts = self.call("notifications", {})["data"]["alerts"]
        self.assertEqual([(alert["price_cents"], alert["previous_price_cents"]) for alert in alerts],
                         [(90000, 90100), (90000, 100000)])

    def test_search_source_uses_pinned_offer_and_excludes_private_entry_fields(self):
        result = self.call("add", {"url": "https://www.momenti.cz/synthetic/", "details": {
            "label": "Private name", "note": "Private note"}})
        entry = result["data"]["entry"]
        self.observe(None, availability="out_of_stock")
        source = self.call("offer_search_source", {"entry_id": entry["entry_id"]})
        self.assertFalse(source["committed"])
        self.assertEqual(source["data"], {"url": "https://www.momenti.cz/synthetic/", "sku": "SYNTHETIC-1",
                                          "existing_shops": ["www.momenti.cz"], "entry_version": entry["version"]})
        self.assertTrue(self.change("remove", self.get(entry))["committed"])
        self.assertEqual(self.call("offer_search_source", {"entry_id": entry["entry_id"]})["code"], "not_found")

    def test_muted_watch_waits_for_a_fresh_low_and_survives_restart(self):
        entry = self.add(mode="recurring")
        self.change("set_price_watch", entry, target_cents=85000)
        self.change("purchase", self.get(entry), unit_price="800")
        self.observe("799.00")
        self.assertEqual(self.call("notifications", {})["data"]["alerts"], [])
        self.change("unmute", self.get(entry))
        self.now += timedelta(days=1)
        self.observe(None, availability="out_of_stock")
        self.assertEqual(self.call("notifications", {})["data"]["alerts"], [])
        self.now += timedelta(days=1)
        self.observe("750.00")
        self.domain.close()
        self.domain = Wishlist(self.path, bot_id=BOT, owner_id=OWNER, clock=lambda: self.now)
        self.application = WebApplication(self.domain)
        self.assertEqual(self.get(entry)["price_watch_target_cents"], 85000)
        self.assertEqual(self.call("notifications", {})["data"]["unread"], 1)

    def test_restock_watch_uses_verified_transitions_and_shared_delivery(self):
        entry = self.add()
        self.observe(None, availability="out_of_stock")
        entry = self.get(entry)
        self.assertIs(entry["restock_watch_enabled"], False)
        self.assertEqual(self.change("set_restock_watch", entry, enabled=1)["code"], "invalid_request")
        self.assertTrue(self.change("set_restock_watch", entry, enabled=True)["committed"])
        self.assertEqual(self.change("set_restock_watch", entry, enabled=False)["code"], "conflict")
        entry = self.get(entry)
        self.assertIs(entry["restock_watch_enabled"], True)
        self.assertFalse(self.change("set_restock_watch", entry, enabled=True)["committed"])
        self.assertIsNone(self.get(entry)["price_watch_target_cents"])

        for kwargs in ({"failed": True}, {"availability": "backorder"}, {"availability": "preorder"}):
            self.now += timedelta(days=1)
            self.observe(**kwargs)
            self.assertEqual(self.call("notifications", {})["data"]["alerts"], [])
        self.domain.close()
        self.domain = Wishlist(self.path, bot_id=BOT, owner_id=OWNER, web_enabled=True, clock=lambda: self.now)
        self.application = WebApplication(self.domain)

        self.now += timedelta(days=1)
        self.observe(availability="limited")
        self.now += timedelta(days=1)
        self.observe()
        inbox = self.call("notifications", {})["data"]
        self.assertEqual(inbox["unread"], 1)
        alert, = inbox["alerts"]
        self.assertEqual((alert["kind"], alert["shop"], alert["price_cents"], alert["target_cents"]),
                         ("restock", "www.momenti.cz", None, None))

        sent = []
        def telegram(_token, method, **kwargs):
            self.assertEqual(method, "sendMessage")
            sent.append(kwargs["text"])
            return {"message_id": 1, "chat": {"id": int(OWNER)}}

        def connect(message):
            return telegram_request(self.domain, message)

        self.assertTrue(deliver_once(connect, BOT + ":synthetic", "https://haven.example", call=telegram))
        self.assertFalse(deliver_once(connect, BOT + ":synthetic", "https://haven.example", call=telegram))
        self.assertEqual(sent, ["Synthetic product\nZnovu skladem na momenti.cz.\n"
                                "https://haven.example/wishlist/items/" + entry["entry_id"]])
        self.call("read_notification", {"id": alert["id"]})
        self.assertEqual(self.call("notifications", {})["data"]["unread"], 0)

        self.now += timedelta(days=1)
        self.observe(None, availability="out_of_stock")
        self.now += timedelta(days=1)
        self.observe()
        self.assertEqual(len(self.call("notifications", {})["data"]["alerts"]), 2)
        self.now += timedelta(days=1)
        self.observe(None, availability="out_of_stock")
        self.assertTrue(self.change("set_restock_watch", self.get(entry), enabled=False)["committed"])
        self.now += timedelta(days=1)
        self.observe()
        self.assertEqual(len(self.call("notifications", {})["data"]["alerts"]), 2)

    def test_reattaching_an_unverified_offer_does_not_create_a_restock(self):
        entry = self.add()
        self.change("set_restock_watch", entry, enabled=True)
        self.observe(None, availability="out_of_stock")
        url = "https://www.fabini.cz/products/synthetic"
        result = self.change("add_offer", self.get(entry), url=url, same_variant=True)
        offer_id = result["data"]["offer_id"]
        self.now += timedelta(seconds=1)
        self.observe()
        self.assertEqual(self.call("notifications", {})["data"]["alerts"], [])
        self.now += timedelta(days=1)
        self.observe(None, availability="out_of_stock")
        self.observe(None, availability="out_of_stock")
        self.assertTrue(self.change("remove_offer", self.get(entry), offer_id=offer_id)["committed"])
        self.now += timedelta(seconds=1)
        self.assertTrue(self.change("add_offer", self.get(entry), url=url, same_variant=True)["committed"])
        self.observe()
        self.assertEqual(self.call("notifications", {})["data"]["alerts"], [])
        self.now += timedelta(days=1)
        self.observe()
        self.assertEqual(self.call("notifications", {})["data"]["alerts"], [])

    def test_restock_watch_respects_recurring_purchase_mute(self):
        entry = self.add(mode="recurring")
        self.change("set_restock_watch", entry, enabled=True)
        self.observe(None, availability="out_of_stock")
        self.change("purchase", self.get(entry), unit_price="800")
        self.now += timedelta(days=1)
        self.observe()
        self.assertEqual(self.call("notifications", {})["data"]["alerts"], [])
        self.change("unmute", self.get(entry))
        self.now += timedelta(days=1)
        self.observe()
        alert, = self.call("notifications", {})["data"]["alerts"]
        self.assertEqual(alert["kind"], "restock")

    def test_restock_alerts_once_only_after_all_tracked_shops_were_unavailable(self):
        entry = self.add()
        self.change("set_restock_watch", entry, enabled=True)
        self.observe()
        self.now += timedelta(seconds=1)
        self.assertTrue(self.change("add_offer", self.get(entry), url="https://www.fabini.cz/products/synthetic",
                                    same_variant=True)["committed"])
        self.observe(None, availability="out_of_stock")
        self.now += timedelta(days=1)
        self.observe()
        self.observe()
        self.assertEqual(self.call("notifications", {})["data"]["alerts"], [])

        self.now += timedelta(days=1)
        self.observe(None, availability="out_of_stock")
        self.observe(failed=True)
        self.now += timedelta(days=1)
        self.observe()
        self.observe(None, availability="out_of_stock")
        self.assertEqual(self.call("notifications", {})["data"]["alerts"], [])

        self.now += timedelta(days=1)
        self.observe(None, availability="out_of_stock")
        self.observe(None, availability="out_of_stock")
        self.now += timedelta(days=1)
        restored = self.observe(availability="limited")
        self.observe()
        alert, = self.call("notifications", {})["data"]["alerts"]
        offer = next(offer for offer in self.get(entry)["offers"] if offer["id"] == restored)
        self.assertEqual(alert["kind"], "restock")
        self.assertIn("://" + alert["shop"] + "/", offer["url"])

    def test_telegram_delivers_one_alert_and_does_not_retry_uncertain_sends(self):
        entry = self.add()
        self.change("set_price_watch", entry, target_cents=90000)
        self.observe("850.00")
        sent = []
        def telegram(token, method, **kwargs):
            sent.append((method, kwargs))
            if len(sent) == 1:
                raise HTTPError("https://example.invalid", 429, "synthetic", {},
                                BytesIO(b'{"parameters":{"retry_after":5}}'))
            if len(sent) == 3:
                raise TimeoutError("synthetic missing delivery acknowledgement")
            return {"message_id": 1, "chat": {"id": int(OWNER)}}
        def connect(message):
            return telegram_request(self.domain, message)
        def deliver():
            return deliver_once(connect, BOT + ":synthetic", "https://haven.example", call=telegram)

        self.assertTrue(deliver())
        self.assertFalse(deliver())
        self.now += timedelta(seconds=5)
        self.assertTrue(deliver())
        self.assertFalse(deliver())
        method, kwargs = sent[-1]
        self.assertEqual(method, "sendMessage")
        self.assertEqual(kwargs["chat_id"], int(OWNER))
        self.assertNotIn("parse_mode", kwargs)
        self.assertIn("https://haven.example/wishlist/items/" + entry["entry_id"], kwargs["text"])
        self.now += timedelta(days=1)
        self.observe("901.00")
        self.now += timedelta(days=1)
        self.observe("800.00")
        self.assertTrue(deliver())
        self.assertIn("Cena klesla o 101\u00a0Kč na 800\u00a0Kč.", sent[-1][1]["text"])
        self.now += timedelta(minutes=2)
        self.assertFalse(deliver())
        self.assertEqual(self.call("notifications", {})["data"]["unread"], 2)
        self.assertEqual([row[0] for row in self.domain.store.db.execute("SELECT telegram_state FROM price_alerts ORDER BY id")],
                         ["sent", "uncertain"])

        self.now += timedelta(days=1)
        self.observe("950.00")
        self.now += timedelta(days=1)
        self.observe("800.00")
        request = {"protocol_version": 1, "operation": "notification.claim"}
        claimed = connect(request)
        self.assertEqual(claimed["code"], "ok")
        self.assertEqual(connect(request)["code"], "empty")
        self.now += timedelta(seconds=61)
        self.assertEqual(connect(request)["code"], "empty")
        self.assertFalse(deliver())
        self.assertEqual(len(sent), 3)

    def test_owner_scoped_mutations_are_atomic_replay_safe_and_versioned(self):
        entry = self.add()
        args = {"entry_id": entry["entry_id"], "expected_version": entry["version"], "unit_price": "800", "quantity": 2, "purchase_date": "2026-11-18"}
        identity = uuid4().hex
        first = self.call("purchase", args, identity)
        self.assertEqual(first["code"], "ok", first)
        self.assertEqual(self.call("purchase", args, identity), first)
        self.assertEqual(self.call("purchase", {**args, "quantity": 3}, identity)["code"], "conflict")
        self.assertEqual(self.domain.store.db.execute("SELECT COUNT(*) FROM purchases").fetchone()[0], 1)
        self.assertEqual(self.change("update", entry, patch={"label": "stale"})["code"], "conflict")
        self.assertEqual(self.call("get", {"entry_id": "wi_" + "f" * 32})["code"], "not_found")
        self.assertEqual(self.call("update", {**args, "owner_id": "100002"})["code"], "invalid_request")

    def test_first_price_reference_and_unknown_legacy_price_are_not_zero(self):
        entry = self.add()
        self.assertIsNone(self.get(entry)["stats90"]["average"])
        self.observe("800.00")
        current = self.get(entry)
        self.assertEqual(current["stats90"]["average"], 80000)
        self.assertEqual(current["stats90"]["minimum"], 80000)
        bought = self.change("purchase", current, unit_price="750", quantity=2, purchase_date="2026-11-18")
        self.assertEqual(bought["code"], "ok")
        row = self.domain.store.db.execute("SELECT * FROM purchases").fetchone()
        self.assertEqual((row["reference_price"] - row["unit_price"]) * row["quantity"], 10000)

    def test_confirmed_alternatives_are_collected_and_ranked_independently(self):
        entry = self.add()
        self.observe()
        self.now += timedelta(minutes=1)
        url = "https://www.fabini.cz/products/synthetic?variant=123"
        args = {"entry_id": entry["entry_id"], "expected_version": entry["version"], "url": url}
        self.assertEqual(self.call("add_offer", args | {"same_variant": False})["code"], "invalid_request")
        self.assertEqual(self.call("add_offer", args | {"url": "https://shop.example.com/x", "same_variant": True})["code"],
                         "offer_unsupported")
        request_id = uuid4().hex
        first = self.call("add_offer", args | {"same_variant": True}, request_id)
        self.assertTrue(first["committed"])
        self.assertEqual(self.call("add_offer", args | {"same_variant": True}, request_id), first)
        alternative = first["data"]["offer_id"]
        current = self.get(entry)
        self.assertEqual(current["url"], entry["url"])
        self.assertIsNone(current["lowest_offer_id"])
        self.assertEqual(self.change("add_offer", entry, url=url, same_variant=True)["code"], "conflict")
        self.assertEqual(self.change("add_offer", current, url=url, same_variant=True)["code"], "offer_exists")
        self.observe("900.00")
        current = self.get(entry)
        self.assertEqual(current["lowest_offer_id"], alternative)
        self.assertEqual([offer["current_price_cents"] for offer in current["offers"]], [100000, 90000])
        overview = self.call("list", {})["data"]["entries"][0]["overview_offer"]
        self.assertEqual(overview, current["overview_offer"])
        self.assertEqual((overview["url"], overview["current_price_cents"], overview["availability"]),
                         (url, 90000, "in_stock"))
        self.assertIsNone(overview["price_change"])
        self.assertEqual(self.call("history", {"entry_id": entry["entry_id"]})["data"]["history"][0]["cents"], 100000)
        alternative_history = {"entry_id": entry["entry_id"], "offer_id": alternative}
        self.assertEqual(self.call("history", alternative_history)["data"]["history"][0]["cents"], 90000)

        self.now += timedelta(days=1)
        self.observe("1000.00")
        self.observe(None, "out_of_stock")
        current = self.get(entry)
        self.assertIsNone(current["lowest_offer_id"])
        self.assertTrue(current["overview_offer"]["primary"])
        self.assertEqual(current["overview_offer"]["current_price_cents"], 100000)
        self.assertEqual(current["offers"][1]["last_price_cents"], 90000)
        self.assertIsNone(current["offers"][1]["current_price_cents"])
        self.assertEqual(self.change("remove_offer", current, offer_id=current["offers"][0]["id"])["code"], "not_found")
        self.assertTrue(self.change("remove_offer", current, offer_id=alternative)["committed"])
        self.assertEqual(self.call("history", alternative_history)["code"], "invalid_request")
        current = self.get(entry)
        self.assertEqual(len(current["offers"]), 1)

        self.now += timedelta(days=1)
        self.observe()
        collection = Collection(self.domain)
        self.assertEqual(collection.handle({"protocol_version": 1, "operation": "collection.claim",
                                            "claim_id": uuid4().hex})["code"], "idle")
        attached = self.change("add_offer", current, url=url, same_variant=True)
        self.assertEqual(attached["data"]["offer_id"], alternative)
        current = self.get(entry)
        self.assertIsNone(current["offers"][1]["current_price_cents"])
        self.assertEqual(current["offers"][1]["last_price_cents"], 90000)
        other = self.call("add", {"url": "https://www.momenti.cz/other-product/"})["data"]["entry"]
        self.assertEqual(self.call("history", alternative_history | {"entry_id": other["entry_id"]})["code"],
                         "invalid_request")

    def test_removing_alternative_discards_its_in_flight_collection(self):
        from tests.test_wishlist_collection import SUCCESS
        entry = self.add()
        self.observe()
        attached = self.change("add_offer", entry, url="https://www.fabini.cz/products/synthetic", same_variant=True)
        collection = Collection(self.domain)
        admitted = collection.handle({"protocol_version": 1, "operation": "collection.claim", "claim_id": uuid4().hex})
        self.assertEqual(admitted["job"]["offer_id"], attached["data"]["offer_id"])
        self.change("remove_offer", self.get(entry), offer_id=admitted["job"]["offer_id"])
        result = collection.handle({"protocol_version": 1, "operation": "collection.complete",
                                    "job": admitted["job"], "result": SUCCESS})
        self.assertEqual(result["code"], "stale")
        self.assertEqual(self.domain.store.db.execute("SELECT COUNT(*) FROM observations").fetchone()[0], 1)

    def test_alza_backfill_reconstructs_stats_with_one_weight_per_day_and_internal_source(self):
        result = self.call("add", {"url": "https://www.alza.cz/synthetic-d100000000.htm"})
        entry_id = result["data"]["entry"]["entry_id"]
        collection = Collection(self.domain, alza_history_enabled=True)

        def complete(result):
            admitted = collection.handle({"protocol_version": 1, "operation": "collection.claim", "claim_id": uuid4().hex})
            self.assertEqual(admitted["job"]["adapter"], "alza-history-v1")
            message = {"protocol_version": 1, "operation": "collection.complete", "job": admitted["job"], "result": result}
            self.assertEqual(collection.handle(message)["code"], "ok")
            self.assertEqual(collection.handle(message)["code"], "ok")

        days = [[(self.now.date() - timedelta(days=offset)).isoformat(), "200.00"] for offset in range(89, 0, -1)]
        current_day = self.now.date().isoformat()
        offer = {"name": "Synthetic item", "sku": "100000000", "price": "110.00", "currency": "CZK",
                 "availability": "unknown", "conditions_verification": "not_verified"}
        complete({"status": "ok", "reason": "structured_offer_candidate", "http_status": 200, "retry_after": 0,
                  "offer": offer, "history": [*days, [current_day, "110.00"]]})
        projected = self.get({"entry_id": entry_id})
        self.assertEqual(projected["stats90"]["average"], 19900)
        self.assertEqual(projected["stats90"]["measured_days"], 90)
        self.assertEqual(projected["latest_availability"]["availability"], "unknown")
        self.assertEqual(projected["latest_availability"]["checked_at"], "2026-11-18T12:00:00.000000Z")
        self.assertNotIn("adapter", str(projected))
        self.assertNotIn("image", projected)
        history = self.call("history", {"entry_id": entry_id})["data"]["history"]
        self.assertEqual(len(history), 90)
        self.assertEqual((history[0]["cents"], history[-1]["cents"]), (20000, 11000))

        self.now += timedelta(days=1)
        picture = "https://image.alza.cz/products/SYN-1/SYN-1.jpg"
        complete({"status": "ok", "reason": "structured_offer_candidate", "http_status": 200, "retry_after": 0,
                  "offer": {**offer, "price": "290.00", "availability": "out_of_stock"}, "image_url": picture,
                  "history": [*days[1:], [current_day, "100.00"], [self.now.date().isoformat(), "290.00"]]})
        projected = self.get({"entry_id": entry_id})
        self.assertEqual(projected["stats90"]["average"], 20000)
        self.assertEqual(projected["latest_availability"]["availability"], "out_of_stock")
        self.assertIsNone(projected["offers"][0]["current_price_cents"])
        self.assertEqual(projected["image"], "/wishlist/api/image/i/" + entry_id[3:])
        self.assertNotIn(picture, str(projected))
        history = self.call("history", {"entry_id": entry_id})["data"]["history"]
        self.assertEqual(len(history), 91)
        checked_at = projected["latest_availability"]["checked_at"]
        self.now += timedelta(days=1)
        complete({"status": "failed", "reason": "network_failed", "http_status": None, "retry_after": 0})
        projected = self.get({"entry_id": entry_id})
        self.assertEqual(projected["latest_availability"]["checked_at"], checked_at)
        self.assertEqual(projected["latest_observation"]["price"], "290.00")
        self.assertIn("image", projected)
        self.assertEqual(self.call("history", {"entry_id": entry_id})["data"]["history"], history)

    def telegram(self, message_id, text):
        return TelegramApplication(self.domain).handle({
            "bot_id": BOT, "user_id": OWNER, "chat_id": OWNER, "chat_type": "private",
            "is_bot": False, "edited": False, "message_id": str(message_id), "text": text})

    def test_collection_and_preview_share_the_watch_range_but_purchases_allow_zero(self):
        entry = self.add()
        self.change("set_price_watch", entry, target_cents=1)
        self.observe("99999999.99")
        self.assertEqual(self.get(entry)["stats90"]["current"], 9999999999)
        self.now += timedelta(days=1)
        collection = Collection(self.domain)
        job = collection.handle({"protocol_version": 1, "operation": "collection.claim", "claim_id": uuid4().hex})["job"]
        offer = {"name": "Product", "sku": "SYNTHETIC-1", "availability": "in_stock",
                 "conditions_verification": "not_verified"}
        for price, currency in (("100000000.00", "CZK"), ("0.00", "CZK"), ("-1.00", "CZK"),
                                ("0.001", "CZK"), ("0.01", "EUR"), ("0,01", "CZK")):
            with self.subTest(price=price, currency=currency):
                if currency == "CZK":
                    with self.assertRaises(ValueError):
                        amount(price)
                result = {"status": "ok", "reason": "structured_offer_candidate", "http_status": 200,
                          "retry_after": 0, "offer": dict(offer, price=price, currency=currency)}
                with self.assertRaises(ValueError):
                    offer_result({"status": "extracted", "offer": result["offer"], "evidence": ["microdata"]},
                                 job["adapter"], "www.momenti.cz", preview=True)
                self.assertEqual(collection.handle({"protocol_version": 1, "operation": "collection.complete",
                                                    "job": job, "result": result})["code"], "invalid_request")
        self.assertEqual(self.call("notifications", {})["data"]["alerts"], [])
        self.assertEqual(self.get(entry)["latest_observation"]["price"], "99999999.99")
        result["offer"].update(price=amount("0.01"), currency="CZK")
        self.assertEqual(collection.handle({"protocol_version": 1, "operation": "collection.complete",
                                            "job": job, "result": result})["code"], "ok")
        self.assertEqual(self.call("notifications", {})["data"]["alerts"][0]["price_cents"], 1)
        self.assertTrue(self.change("purchase", self.get(entry), unit_price="0,00")["committed"])

    def test_bad_legacy_price_is_retained_but_never_used_for_history_or_crossings(self):
        entry = self.add()
        self.change("set_price_watch", entry, target_cents=90000)
        self.observe()
        self.now += timedelta(days=1)
        self.observe("1200.00")
        db = self.domain.store.db
        db.execute("UPDATE observations SET price='100000000.00' WHERE sequence=2")
        other = self.call("add", {"url": "https://shop.example.com/other"})
        self.assertTrue(other["committed"])
        self.assertEqual(len(self.call("list", {})["data"]["entries"]), 2)
        self.change("remove", other["data"]["entry"])
        current = self.get(entry)
        self.assertEqual(current["collection_reason"], "offer_unverified")
        self.assertEqual(current["overview_offer"]["status"], "failed")
        self.assertIsNone(current["stats90"]["current"])
        self.assertEqual(current["stats90"]["average"], 100000)
        self.assertEqual(current["latest_observation"]["price"], "1000.00")
        history = self.call("history", {"entry_id": entry["entry_id"]})["data"]["history"]
        self.assertEqual([row["cents"] for row in history], [100000])
        self.assertEqual(self.call("notifications", {})["data"]["alerts"], [])
        # Sequence still distinguishes a bad latest price if timestamps coincide.
        db.execute("UPDATE observations SET observed_at=? WHERE sequence=1", (stamp(self.now),))
        self.assertIsNone(self.get(entry)["stats90"]["current"])
        self.assertIsNone(self.get(entry)["offers"][0]["current_price_cents"])
        self.now += timedelta(days=1)
        self.observe("800.00")
        self.assertEqual(self.call("notifications", {})["data"]["alerts"][0]["previous_price_cents"], 100000)
        self.assertEqual(db.execute("SELECT price FROM observations WHERE sequence=2").fetchone()[0], "100000000.00")

    def test_bad_imported_prices_do_not_hide_valid_days(self):
        entry = self.call("add", {"url": "https://www.alza.cz/synthetic-d100000000.htm"})["data"]["entry"]
        db = self.domain.store.db
        key = "collection_history:" + db.execute("SELECT offer_id FROM offers").fetchone()[0]
        db.execute("INSERT INTO metadata VALUES (?,?)", (key, json.dumps(["2026-11-18", {
            "2026-11-14": "0.00", "2026-11-15": "100000000.00", "2026-11-16": "3.123", "2026-11-17": "2.00"}])))
        self.assertEqual(self.get(entry)["stats90"]["average"], 200)
        history = self.call("history", {"entry_id": entry["entry_id"]})["data"]["history"]
        self.assertEqual([row["cents"] for row in history], [200])

    def test_manual_failure_shares_dated_history_and_preserves_automatic_schedule(self):
        entry = self.add()
        self.change("set_price_watch", entry, target_cents=100000)
        self.observe()
        before = self.get(entry)
        self.now += timedelta(minutes=30)
        self.change("refresh", before)
        self.observe(failed=True)
        for legacy in (False, True):
            if legacy:
                self.domain.store.db.execute("UPDATE offers SET collection_status='ok'")
            detail = self.get(entry)
            overview = self.call("list", {})["data"]["entries"][0]
            self.assertEqual(detail["collection_status"], "failed")
            self.assertEqual(detail["collection_reason"], "network_failed")
            self.assertEqual(detail["next_collection_at"], before["next_collection_at"])
            self.assertIsNone(detail["stats90"]["current"])
            self.assertIsNone(overview["stats90"]["saving"])
            for offer in (overview["overview_offer"], detail["offers"][0]):
                self.assertEqual(offer["status"], "failed")
                self.assertIsNone(offer["current_price_cents"])
                self.assertEqual(offer["last_price_cents"], 100000)
                self.assertEqual(offer["last_price_at"], before["latest_observation"]["observed_at"])
        self.assertIn("Poslední ověřená cena: 1000.00 CZK · 2026-11-18", self.telegram(1, "wl detail #1")["reply"])
        self.now += timedelta(days=1)
        self.observe()
        self.assertEqual(self.get(entry)["stats90"]["current"], 100000)
        self.assertEqual(len(self.call("notifications", {})["data"]["alerts"]), 1)
        self.change("purchase", self.get(entry), unit_price="1000")
        self.assertIsNone(self.get(entry)["stats90"]["current"])

    def test_stock_filters_and_telegram_use_the_same_verified_prague_day(self):
        self.now = datetime(2026, 11, 18, 23, 30, tzinfo=UTC)
        entry = self.add("recurring")
        self.observe()
        self.change("purchase", self.get(entry), unit_price="10")
        self.assertEqual(self.summary(filters={"stock": "in_stock"})["total"]["count"], 1)
        self.now += timedelta(days=1, hours=2)
        self.assertEqual(self.get(entry)["collection_status"], "stale")
        self.assertIsNone(self.get(entry)["stats90"]["current"])
        self.assertIn("Poslední ověřená cena: 1000.00 CZK · 2026-11-19", self.telegram(4, "wl detail #1")["reply"])
        self.observe(failed=True)
        self.assertEqual(self.get(entry)["collection_status"], "pending")
        self.assertIsNone(self.get(entry)["stats90"]["current"])
        self.assertEqual(self.summary(filters={"stock": "in_stock"})["total"]["count"], 0)
        self.assertEqual(self.summary(filters={"stock": "unknown"})["total"]["count"], 1)
        self.now += timedelta(minutes=16)
        self.observe()
        self.assertEqual(self.summary(filters={"stock": "in_stock"})["total"]["count"], 1)

    def test_explicit_pause_survives_backfill_correction_and_void(self):
        entry = self.add("recurring")
        until = stamp(self.now + timedelta(days=60))
        paused = self.telegram(1, "wl pauza #1 " + until)
        self.assertTrue(paused["committed"], paused)
        self.change("purchase", self.get(entry), unit_price="10", purchase_date="2026-10-10")
        self.assertEqual(self.get(entry)["notifications_muted_until"], until)
        self.change("correct_purchase", self.get(entry), purchase_id=1, unit_price="10", purchase_date="2026-11-18")
        self.assertEqual(self.get(entry)["notifications_muted_until"], until)
        self.assertTrue(self.change("void_purchase", self.get(entry), purchase_id=1)["committed"])
        self.assertEqual(self.get(entry)["notifications_muted_until"], until)
        self.now += timedelta(days=61)
        self.assertNotIn("Upozornění pozastavena", self.telegram(2, "wl detail #1")["reply"])

    def test_backdating_and_corrections_use_latest_effective_purchase_not_input_order(self):
        entry = self.add("recurring")
        self.change("purchase", entry, unit_price="10")
        self.change("purchase", self.get(entry), unit_price="5", purchase_date="2026-09-01")
        self.assertEqual(self.get(entry)["notifications_muted_until"], "2026-12-18T12:00:00.000000Z")
        self.change("correct_purchase", self.get(entry), purchase_id=1, unit_price="10", purchase_date="2026-10-10")
        self.assertEqual(self.get(entry)["notifications_muted_until"], "2026-11-09T11:00:00.000000Z")
        self.change("void_purchase", self.get(entry), purchase_id=2)
        self.assertEqual(self.get(entry)["notifications_muted_until"], "2026-11-09T11:00:00.000000Z")
        self.assertTrue(self.change("void_purchase", self.get(entry), purchase_id=1)["committed"])
        self.assertIsNone(self.get(entry)["notifications_muted_until"])

    def test_void_and_correction_respect_manual_resume_even_at_the_same_instant(self):
        entry = self.add("recurring")
        self.change("purchase", entry, unit_price="10")
        self.change("unmute", self.get(entry))
        self.change("purchase", self.get(entry), unit_price="12")
        self.assertTrue(self.change("void_purchase", self.get(entry), purchase_id=2)["committed"])
        self.assertTrue(self.change("correct_purchase", self.get(entry), purchase_id=1,
                                    unit_price="11", purchase_date="2026-11-17")["committed"])
        self.assertIsNone(self.get(entry)["notifications_muted_until"])
        self.assertEqual(self.change("void_purchase", self.get(entry), purchase_id=1)["code"], "conflict")

    def test_telegram_and_web_purchases_use_prague_calendar_days_and_replay_once(self):
        self.now = datetime(2026, 10, 10, 15, tzinfo=UTC)
        entry = self.add("recurring")
        first = self.telegram(1, "wl koupeno #1")
        self.assertTrue(first["committed"], first)
        self.assertEqual(self.telegram(1, "wl koupeno #1"), first)
        self.assertEqual(self.get(entry)["notifications_muted_until"], "2026-11-09T16:00:00.000000Z")
        self.now += timedelta(hours=2)
        self.change("purchase", self.get(entry), unit_price="5")
        self.assertEqual(self.get(entry)["notifications_muted_until"], "2026-11-09T18:00:00.000000Z")
        self.assertEqual(self.domain.store.db.execute("SELECT count(*) FROM purchases").fetchone()[0], 2)

    def test_recurring_purchase_mutes_only_notifications_and_collection_continues(self):
        entry = self.add("recurring")
        self.observe()
        bought = self.change("purchase", self.get(entry), unit_price="120", quantity=3, purchase_date="2026-11-18")
        current = bought["data"]["entry"]
        self.assertEqual(current["state"], "active")
        self.assertIsNotNone(current["notifications_muted_until"])
        self.now += timedelta(days=1, seconds=1)
        self.observe("900.00")
        self.assertEqual(self.get(entry)["latest_observation"]["price"], "900.00")
        self.assertEqual(self.change("unmute", self.get(entry))["code"], "ok")

    def test_daily_average_and_missing_days_use_prague_dates(self):
        entry = self.add()
        self.observe("100.00")
        self.now += timedelta(minutes=11)
        self.change("refresh", self.get(entry))
        self.observe("200.00")
        self.now += timedelta(days=2)
        self.observe("300.00")
        current = self.get(entry)
        self.assertEqual(current["stats90"]["average"], 22500)
        self.assertEqual(current["stats90"]["measured_days"], 2)

    def test_stock_without_price_retains_history_and_hides_current_comparison(self):
        entry = self.add()
        self.observe()
        self.now += timedelta(days=1, seconds=1)
        self.observe(None, "out_of_stock")
        current = self.get(entry)
        self.assertEqual(current["stats90"]["average"], 100000)
        self.assertIsNone(current["stats90"]["current"])
        self.assertIsNone(current["stats90"]["saving"])
        self.assertEqual(current["latest_observation"]["price"], "1000.00")

    def test_purchase_correction_keeps_reference_and_cancellation_restores_state(self):
        entry = self.add("recurring")
        self.observe()
        self.change("purchase", self.get(entry), unit_price="800", quantity=2, purchase_date="2026-11-18")
        purchase = self.call("purchases", {"entry_id": entry["entry_id"]})["data"]["purchases"][0]
        self.now += timedelta(days=1, seconds=1)
        self.observe("2000.00")
        self.change("correct_purchase", self.get(entry), purchase_id=purchase["id"], unit_price="700", quantity=2, purchase_date="2026-11-18")
        row = self.domain.store.db.execute("SELECT * FROM purchases").fetchone()
        self.assertEqual((row["reference_price"], row["unit_price"]), (100000, 70000))
        result = self.change("void_purchase", self.get(entry), purchase_id=purchase["id"])
        self.assertEqual(result["code"], "ok", result)
        self.assertIsNone(result["data"]["entry"]["notifications_muted_until"])
        self.assertEqual(result["data"]["entry"]["state"], "active")

    def test_cancellation_cannot_undo_newer_lifecycle_but_metadata_edits_are_safe(self):
        entry = self.add("recurring")
        self.change("purchase", entry, unit_price="120", purchase_date="2026-11-18")
        purchase = self.call("purchases", {"entry_id": entry["entry_id"]})["data"]["purchases"][0]
        self.change("update", self.get(entry), patch={"note": "new note"})
        self.change("unmute", self.get(entry))
        self.assertEqual(self.change("void_purchase", self.get(entry), purchase_id=purchase["id"])["code"], "conflict")

    def test_manual_refresh_runs_during_shop_backoff_without_using_automatic_retry(self):
        entry = self.add()
        self.observe()
        self.now += timedelta(days=1)
        collection = Collection(self.domain)
        automatic = collection.handle({"protocol_version": 1, "operation": "collection.claim",
                                       "claim_id": uuid4().hex})
        blocked = {"status": "blocked", "reason": "source_http_429", "http_status": 429, "retry_after": 60}
        collection.handle({"protocol_version": 1, "operation": "collection.complete",
                           "job": automatic["job"], "result": blocked})
        self.now += timedelta(seconds=1)
        before = self.get(entry)
        result = self.change("refresh", before)
        self.assertEqual(result["data"]["refresh_status"], "queued")
        manual = collection.handle({"protocol_version": 1, "operation": "collection.claim",
                                    "claim_id": uuid4().hex})
        self.assertEqual(manual["job"]["offer_id"], automatic["job"]["offer_id"])
        self.assertEqual(self.change("refresh", self.get(entry))["data"]["refresh_status"], "running")
        self.assertEqual(collection.handle({"protocol_version": 1, "operation": "collection.complete",
                                            "job": manual["job"], "result": blocked})["code"], "ok")
        after = self.get(entry)
        self.assertEqual(after["next_collection_at"], before["next_collection_at"])
        self.assertEqual(after["collection_status"], "pending")
        self.assertEqual(after["collection_reason"], "source_http_429")
        self.assertEqual(after["last_attempt_at"], stamp(self.now))
        self.assertEqual(collection.handle({"protocol_version": 1, "operation": "collection.claim",
                                            "claim_id": uuid4().hex})["code"], "idle")

    def test_history_pages_are_signed_and_preserve_all_observations(self):
        entry = self.add()
        for _ in range(130):
            self.observe()
            self.now += timedelta(days=1, seconds=1)
        first = self.call("history", {"entry_id": entry["entry_id"]})["data"]
        self.assertEqual(len(first["history"]), 128)
        cursor = first["cursor"]
        second = self.call("history", {"entry_id": entry["entry_id"], "cursor": cursor})["data"]
        self.assertEqual(len(second["history"]), 2)
        self.assertIsNone(second["cursor"])
        self.assertEqual(self.call("history", {"entry_id": entry["entry_id"], "cursor": cursor + "x"})["code"], "invalid_request")
        self.domain.store.db.execute("UPDATE observations SET currency='EUR' WHERE sequence=128")
        first = self.call("history", {"entry_id": entry["entry_id"]})["data"]
        self.assertEqual(len(first["history"]), 128)
        second = self.call("history", {"entry_id": entry["entry_id"], "cursor": first["cursor"]})["data"]
        self.assertEqual(len(second["history"]), 1)
        self.assertIsNone(second["cursor"])

    def test_web_highlights_latest_price_transition_and_verified_restock_without_rewriting_history(self):
        entry = self.add()
        self.observe("1000.00")
        first = self.get(entry)
        self.assertIsNone(first["stats90"]["price_change"])
        self.assertIsNone(first["stock_change"])

        self.now += timedelta(days=1)
        self.observe("750.00")
        drop = self.get(entry)["stats90"]["price_change"]
        self.assertEqual(drop["delta"], -25000)

        self.now += timedelta(days=1)
        self.observe(None, "out_of_stock")
        unavailable = self.get(entry)
        self.assertIsNone(unavailable["stats90"]["current"])
        self.assertEqual(unavailable["stock_change"]["previous"], "in_stock")

        self.now += timedelta(days=1)
        self.observe("750.00")
        restock = self.get(entry)["stock_change"]
        self.assertEqual(restock["previous"], "out_of_stock")

        self.now += timedelta(days=1)
        self.observe("750.00")
        current = self.get(entry)
        self.assertEqual(current["stats90"]["price_change"], drop)
        self.assertEqual(current["stock_change"], restock)
        history = self.call("history", {"entry_id": entry["entry_id"]})["data"]["history"]
        self.assertEqual([row["cents"] for row in history], [100000, 75000, 75000, 75000])

    def test_sold_out_price_is_kept_but_never_an_achievable_reference(self):
        entry = self.add()
        self.observe("100.00")
        self.now += timedelta(days=1)
        self.observe("20.00", "out_of_stock")
        sold_out = self.get(entry)["stats90"]
        self.assertIsNone(sold_out["current"])
        self.assertEqual((sold_out["minimum"], sold_out["usual"], sold_out["usual_days"]), (10000, 10000, 1))
        self.change("set_price_watch", self.get(entry), target_cents=10000)
        self.now += timedelta(days=1)
        self.observe("100.00")
        current = self.get(entry)["stats90"]
        self.assertEqual((current["minimum"], current["usual"], current["usual_days"]), (10000, 10000, 2))
        self.assertEqual(current["price_change"]["delta"], 0)
        # Existing purchase references keep the documented mean of all prices.
        self.assertEqual((current["average"], current["measured_days"]), (7333, 3))
        self.assertEqual(self.call("notifications", {})["data"]["alerts"][0]["previous_price_cents"], 10000)
        history = self.call("history", {"entry_id": entry["entry_id"]})["data"]["history"]
        self.assertEqual([(row["cents"], row.get("unavailable", False)) for row in history],
                         [(10000, False), (2000, True), (10000, False)])

    def test_stated_original_price_lasts_only_while_the_shop_states_it(self):
        entry = self.add()
        self.observe("202.00", original="269.00")
        claimed = self.get(entry)
        self.assertEqual(claimed["offers"][0]["original_price_cents"], 26900)
        self.assertEqual(claimed["overview_offer"]["original_price_cents"], 26900)
        self.now += timedelta(days=1)
        self.observe(failed=True)
        self.assertIsNone(self.get(entry)["offers"][0]["original_price_cents"])
        self.now += timedelta(days=1)
        self.observe("202.00")
        self.assertIsNone(self.get(entry)["overview_offer"]["original_price_cents"])
        for original in ("202.00", "100.00", "269", 269, None):
            result = {"status": "ok", "reason": "structured_offer_candidate", "http_status": 200, "retry_after": 0,
                      "original_price": original, "offer": {
                          "name": "Synthetic", "sku": "1", "price": "202.00", "currency": "CZK",
                          "availability": "in_stock", "conditions_verification": "not_verified"}}
            with self.assertRaisesRegex(ValueError, "collection_original_price"):
                validate_result(result)

    def test_usual_price_is_a_daily_median_for_each_displayed_offer(self):
        entry = self.add()
        for price in ("200.00", "200.00", "150.01", "150.00"):
            self.observe(price)
            self.now += timedelta(days=1)
        stats = self.get(entry)["stats90"]
        self.assertEqual((stats["usual"], stats["usual_days"]), (17501, 4))
        self.assertTrue(self.change("add_offer", self.get(entry), url="https://www.ifantazie.cz/synthetic/",
                                    same_variant=True)["committed"])
        self.observe("100.00")
        offer = self.get(entry)["overview_offer"]
        self.assertFalse(offer["primary"])
        self.assertEqual((offer["usual_price_cents"], offer["usual_days"]), (10000, 1))

    def test_new_telegram_links_default_to_once_without_purpose_question(self):
        event = {"bot_id": BOT, "user_id": OWNER, "chat_id": OWNER, "chat_type": "private", "is_bot": False,
                 "edited": False, "message_id": "1", "text": "https://shop.example.com/item"}
        result = TelegramApplication(self.domain).handle(event)
        self.assertEqual(result["code"], "ok", result)
        row = self.domain.store.db.execute("SELECT * FROM entries").fetchone()
        self.assertEqual(row["purchase_mode"], "once")
        self.assertEqual(row["classification"], "complete")

    def test_invalid_price_or_url_patch_cannot_partially_write(self):
        entry = self.add()
        for args in ({"unit_price": "-1"}, {"unit_price": "1", "quantity": True}, {"unit_price": "1", "purchase_date": "2027-01-01"}):
            self.assertEqual(self.change("purchase", entry, **args)["code"], "invalid_request")
        self.assertEqual(self.domain.store.db.execute("SELECT COUNT(*) FROM purchases").fetchone()[0], 0)
        self.assertEqual(self.change("update", entry, patch={"url": "https://other.example.com/"})["code"], "invalid_request")

    def summary(self, **args):
        result = self.call("statistics", {"filters": {"state": "all"}, **args})
        self.assertEqual(result["code"], "ok", result)
        return result["data"]

    def test_statistics_include_all_purchases_without_opening_details_and_follow_state_filter(self):
        entry = self.add()
        self.observe()
        self.change("purchase", self.get(entry), unit_price="800", quantity=2)
        total = self.summary()["total"]
        self.assertEqual(total, {"count": 1, "spending": "160000", "savings": "40000", "unknown_price": 0, "unknown_reference": 0})
        self.assertEqual(self.summary(filters={})["total"]["count"], 0)
        self.assertEqual(self.summary(filters={"state": "purchased"})["total"], total)
        self.change("remove", self.get(entry))
        self.assertEqual(self.summary()["total"]["count"], 0)
        self.assertEqual(self.summary(filters={"state": "removed"})["total"], total)

    def test_statistics_use_purchase_category_after_moves_and_other_current_filters(self):
        entry = self.add("recurring")
        self.change("update", entry, patch={"label": "Česká pánev"})
        self.change("purchase", self.get(entry), unit_price="200")
        self.change("update", self.get(entry), patch={"category": "gifts"})
        data = self.summary(filters={"category": "home", "search": "ČESKÁ", "mode": "recurring", "shop": "www.momenti.cz", "stock": "unknown"})
        self.assertEqual(data["total"]["count"], 1)
        self.assertEqual(data["categories"][0]["category"], "home")
        self.assertEqual(self.summary(filters={"category": "gifts"})["total"]["count"], 0)
        self.assertEqual(self.summary(filters={"search": "jiný výrobek"})["total"]["count"], 0)
        self.assertEqual(self.summary(filters={"stock": "in_stock"})["total"]["count"], 0)
        self.assertEqual(self.summary(filters={"mode": "once"})["total"]["count"], 0)
        self.assertEqual(self.summary(filters={"shop": "other.example.com"})["total"]["count"], 0)

    def test_purchase_statistics_pages_match_the_totals_and_keep_removed_history(self):
        entry = self.add("recurring")
        self.change("update", entry, patch={"label": "Česká pánev"})
        self.observe()
        for date, price, quantity in (("2026-11-18", "800", 2), ("2026-11-17", "1000", 1),
                                      ("2026-11-18", "1200", 1), ("2026-11-18", "100", 1)):
            self.change("purchase", self.get(entry), unit_price=price, quantity=quantity, purchase_date=date)
        db = self.domain.store.db
        db.execute("UPDATE purchases SET unit_price=NULL WHERE sequence=2")
        self.change("void_purchase", self.get(entry), purchase_id=4)
        self.change("update", self.get(entry), patch={"category": "gifts"})
        self.change("remove", self.get(entry))
        filters = {"state": "history", "category": "home", "search": "ČESKÁ"}
        with patch("scripts.wishlist_web_domain.STATISTICS_PAGE_SIZE", 2):
            first = self.summary(filters=filters, purchase_cursor=None)
            last = self.summary(filters=filters, purchase_cursor=first["purchase_cursor"])
        self.assertEqual([row["id"] for row in first["purchases"]], ["3", "1"])
        self.assertEqual([row["id"] for row in last["purchases"]], ["2"])
        self.assertIsNone(last["purchase_cursor"])
        self.assertEqual(last["total"], first["total"])
        self.assertEqual(first["total"], {"count": 3, "spending": "280000", "savings": "20000",
                                          "unknown_price": 1, "unknown_reference": 0})
        self.assertEqual(first["purchases"][1], {"id": "1", "entry_id": entry["entry_id"], "label": "Česká pánev",
                                                  "date": "2026-11-18", "category": "home", "quantity": 2,
                                                  "unit_price": 80000, "reference": 100000,
                                                  "spending": "160000", "savings": "40000"})
        self.assertEqual(first["purchases"][0]["savings"], "-20000")
        self.assertIsNone(last["purchases"][0]["spending"])
        self.assertIsNone(last["purchases"][0]["savings"])
        self.assertNotIn("purchases", self.summary(filters=filters))

    def test_unknown_price_reference_zero_and_net_overpayment_are_distinct(self):
        entry = self.add("recurring")
        for _ in range(3):
            self.change("purchase", self.get(entry), unit_price="100")
        db = self.domain.store.db
        rows = db.execute("SELECT sequence FROM purchases ORDER BY sequence").fetchall()
        db.execute("UPDATE purchases SET unit_price=NULL WHERE sequence=?", (rows[0][0],))
        db.execute("UPDATE purchases SET reference_price=50,unit_price=100 WHERE sequence=?", (rows[1][0],))
        total = self.summary()["total"]
        self.assertEqual(total, {"count": 3, "spending": "10100", "savings": "-50", "unknown_price": 1, "unknown_reference": 1})
        db.execute("UPDATE purchases SET unit_price=NULL")
        self.assertIsNone(self.summary()["total"]["spending"])
        self.assertIsNone(self.summary()["total"]["savings"])
        db.execute("UPDATE purchases SET unit_price=0,reference_price=0 WHERE sequence=?", (rows[1][0],))
        self.assertEqual(self.summary()["total"]["spending"], "0")
        self.assertEqual(self.summary()["total"]["savings"], "0")

    def test_month_year_and_all_periods_and_prague_legacy_dates(self):
        entry = self.add("recurring")
        self.change("purchase", entry, unit_price="100", purchase_date="2026-10-31")
        db = self.domain.store.db
        db.execute("UPDATE purchases SET purchase_date=NULL,purchased_at='2026-10-31T23:30:00Z'")
        self.assertEqual(self.summary()["total"]["count"], 1)  # November in Prague.
        self.assertEqual(self.summary(date="2026-10-01")["total"]["count"], 0)
        db.execute("UPDATE purchases SET purchase_date='2025-11-18'")
        self.assertEqual(self.summary(period="year")["total"]["count"], 0)
        self.assertEqual(self.summary(period="year", date="2025-02-01")["total"]["count"], 1)
        self.assertEqual(self.summary(period="all")["total"]["count"], 1)
        self.assertEqual(self.summary(date="2024-02-01")["end"], "2024-02-29")

    def test_corrections_and_voids_update_totals_without_reclassifying_purchase(self):
        entry = self.add("recurring")
        self.observe()
        self.change("purchase", self.get(entry), unit_price="800", quantity=2)
        purchase = self.call("purchases", {"entry_id": entry["entry_id"]})["data"]["purchases"][0]
        self.change("update", self.get(entry), patch={"category": "gifts", "note": "Later metadata"})
        self.change("correct_purchase", self.get(entry), purchase_id=purchase["id"], unit_price="1200", quantity=3, purchase_date="2026-11-18")
        total = self.summary(filters={"category": "home"})["total"]
        self.assertEqual((total["spending"], total["savings"]), ("360000", "-60000"))
        self.change("void_purchase", self.get(entry), purchase_id=purchase["id"])
        self.assertEqual(self.summary()["total"]["count"], 0)
        self.assertEqual(self.summary()["total"]["spending"], "0")
        self.assertEqual(self.get(entry)["note"], "Later metadata")

    def test_statistics_reject_untrusted_filters_are_read_only_and_refuse_partial_totals(self):
        for args in ({"owner_id": "100002"}, {"filters": {"owner_id": "100002"}}, {"filters": []},
                     {"filters": {"state": "paused"}}, {"filters": {"search": "x" * 201}},
                     {"period": "quarter"}, {"date": "2026-02-30"}, {"date": "2027-01-01"},
                     {"purchase_cursor": "2026-02-30:2"}, {"purchase_cursor": "2026-11-18:9223372036854775808"},
                     {"purchase_cursor": {}}, {"purchase_cursor": 2}):
            self.assertEqual(self.call("statistics", args)["code"], "invalid_request")
        entry = self.add("recurring")
        self.change("purchase", entry, unit_price="100")
        self.change("purchase", self.get(entry), unit_price="200")
        before = self.domain.store.db.execute("SELECT COUNT(*) FROM receipts").fetchone()[0]
        self.summary()
        self.assertEqual(self.domain.store.db.execute("SELECT COUNT(*) FROM receipts").fetchone()[0], before)
        with patch("scripts.wishlist_web_domain.STATISTICS_PURCHASES", 1):
            self.assertEqual(self.call("statistics", {})["code"], "unavailable")
        with patch("scripts.wishlist_web_domain.STATISTICS_ENTRIES", 0):
            self.assertEqual(self.call("statistics", {})["code"], "unavailable")

    def test_statistics_decimal_strings_preserve_large_exact_totals(self):
        entry = self.add("recurring")
        self.change("purchase", entry, unit_price="99999999.99", quantity=9999)
        db = self.domain.store.db
        original = dict(db.execute("SELECT * FROM purchases").fetchone())
        for _ in range(100):
            row = {key: value for key, value in original.items() if key != "sequence"}
            row["request_id"] = uuid4().hex
            db.execute("INSERT INTO receipts VALUES (?,?,?,?,?)", (row["request_id"], OWNER, "synthetic", "{}", "2026-11-18"))
            db.execute(f"INSERT INTO purchases ({','.join(row)}) VALUES ({','.join('?' for _ in row)})", tuple(row.values()))
        self.assertEqual(self.summary()["total"]["spending"], str(9999999999 * 9999 * 101))

    def test_statistics_exclude_another_owner_even_with_unfiltered_period(self):
        db = self.domain.store.db
        entry = self.add("recurring")
        self.change("purchase", entry, unit_price="100")
        for table in ("entries", "offers", "receipts", "purchases"):
            original = dict(db.execute(f"SELECT * FROM {table} LIMIT 1").fetchone())
            row = {key: ("100002" if key == "owner_id" else "wi_" + "f" * 32 if key == "entry_id" else
                         "of_" + "f" * 32 if key == "offer_id" else "f" * 64 if key == "request_id" else value)
                   for key, value in original.items() if key != "sequence"}
            db.execute(f"INSERT INTO {table} ({','.join(row)}) VALUES ({','.join('?' for _ in row)})", tuple(row.values()))
        self.assertEqual(self.summary(period="all")["total"]["count"], 1)


class SocketTests(unittest.IsolatedAsyncioTestCase):
    async def test_gateway_peer_is_distinct_and_cannot_invoke_collector_or_telegram(self):
        with tempfile.TemporaryDirectory(prefix="hw6-") as temporary:
            root = Path(temporary)
            domain = Wishlist(root / "db", bot_id=BOT, owner_id=OWNER, web_enabled=True)
            web_directory = root / "web"
            web_directory.mkdir(mode=0o700)
            server = WebServer(domain, web_directory / "web.sock", ingress_uid=os.geteuid())
            ingress = Server(domain, root / "coordinator.sock", ingress_uid=os.geteuid())
            await server.start()
            endpoint = {"socket": str(web_directory / "web.sock"), "service_uid": os.geteuid()}
            try:
                await ingress.start()
                result = await socket_request(endpoint, {"protocol_version": 1, "operation": "web.list", "request_id": uuid4().hex, "arguments": {}})
                self.assertEqual(result["code"], "ok")
                result = await socket_request(endpoint, {"protocol_version": 1, "operation": "collection.claim", "claim_id": uuid4().hex})
                self.assertEqual(result["code"], "invalid_request")
                claim = {"protocol_version": 1, "operation": "notification.claim"}
                self.assertEqual((await socket_request(endpoint, claim))["code"], "invalid_request")
                coordinator = endpoint | {"socket": str(root / "coordinator.sock")}
                self.assertEqual((await socket_request(coordinator, claim))["code"], "empty")
                ingress.ingress_uid += 1
                self.assertEqual((await socket_request(coordinator, claim))["code"], "denied")
                server.ingress_uid += 1
                result = await socket_request(endpoint, {"protocol_version": 1, "operation": "web.list", "request_id": uuid4().hex, "arguments": {}})
                self.assertEqual(result["code"], "denied")
            finally:
                await ingress.close()
                await server.close()
                domain.close()


class RecoveryTests(unittest.TestCase):
    def test_schema_seven_preserves_six_purchases_without_guessing_their_category(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "state"
            with patch("scripts.wishlist_store.MIGRATIONS", MIGRATIONS[:6]):
                legacy = Wishlist(path, bot_id=BOT, owner_id=OWNER)
            application = TelegramApplication(legacy)
            def event(text, identity):
                return {"bot_id": BOT, "user_id": OWNER, "chat_id": OWNER, "chat_type": "private",
                        "is_bot": False, "edited": False, "message_id": identity, "text": text}
            application.handle(event("https://shop.example.com/legacy", "1"))
            token = legacy.store.db.execute("SELECT token FROM clarifications").fetchone()[0]
            application.handle(event("wl dopln " + token + " pro mě opakovaně", "2"))
            application.handle(event("wl koupeno #1", "3"))
            legacy.store.db.execute("UPDATE entries SET category='home'")
            original = dict(legacy.store.db.execute("SELECT * FROM purchases").fetchone())
            legacy.close()
            with patch("scripts.wishlist_store.MIGRATIONS", MIGRATIONS[:7]):
                current = Wishlist(path, bot_id=BOT, owner_id=OWNER, web_enabled=True)
            try:
                purchase = dict(current.store.db.execute("SELECT * FROM purchases").fetchone())
                self.assertEqual(purchase.pop("category"), "uncategorized")
                self.assertEqual(purchase, original)
                self.assertEqual(current.store.db.execute("PRAGMA user_version").fetchone()[0], 7)
                self.assertEqual(current.store.db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertEqual(current.store.db.execute("PRAGMA foreign_key_check").fetchall(), [])
            finally:
                current.close()
            with patch("scripts.wishlist_store.MIGRATIONS", MIGRATIONS[:6]), self.assertRaises(ValueError):
                Wishlist(path, bot_id=BOT, owner_id=OWNER)

    def test_schema_nine_expands_categories_and_preserves_existing_purchase_history(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "state"
            now = datetime(2026, 11, 20, 12, tzinfo=UTC)
            settings = dict(bot_id=BOT, owner_id=OWNER, web_enabled=True, clock=lambda: now)

            def call(operation, arguments):
                result = WebApplication(domain).handle({"protocol_version": 1, "operation": "web." + operation,
                                                        "arguments": arguments, "request_id": uuid4().hex})
                self.assertEqual(result["code"], "ok", result)
                return result["data"]

            with patch("scripts.wishlist_store.MIGRATIONS", MIGRATIONS[:8]):
                domain = Wishlist(path, **settings)
            try:
                entry = call("add", {"url": "https://shop.example.com/legacy",
                                     "details": {"category": "kitchen", "purchase_mode": "recurring"}})["entry"]
                ref = {"entry_id": entry["entry_id"], "expected_version": entry["version"]}
                call("purchase", ref | {"unit_price": "250", "quantity": 2})
                tables = ("entries", "offers", "purchases")
                original = [dict(domain.store.db.execute(f"SELECT * FROM {table}").fetchone()) for table in tables]
            finally:
                domain.close()

            with patch("scripts.wishlist_store.MIGRATIONS", MIGRATIONS[:9]):
                domain = Wishlist(path, **settings)
            try:
                db = domain.store.db
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 9)
                self.assertEqual([dict(db.execute(f"SELECT * FROM {table}").fetchone()) for table in tables], original)
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute("UPDATE entries SET category='invalid'")
                for category in ("clothing", "fitness"):
                    entry = call("get", {"entry_id": entry["entry_id"]})["entry"]
                    ref = {"entry_id": entry["entry_id"], "expected_version": entry["version"]}
                    edited = call("update", ref | {"patch": {"category": category}})["entry"]
                    self.assertEqual(edited["category"], category)
                    call("purchase", ref | {"expected_version": edited["version"], "unit_price": "100"})
                    summary = call("statistics", {"filters": {"category": category}})
                    self.assertEqual(summary["total"]["count"], 1)
                self.assertEqual(dict(db.execute("SELECT * FROM purchases ORDER BY sequence LIMIT 1").fetchone()),
                                 original[2])
            finally:
                domain.close()

    def test_schema_ten_keeps_original_offer_identity_and_observations(self):
        from tests.test_wishlist_collection import SUCCESS
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "state"
            settings = dict(bot_id=BOT, owner_id=OWNER, web_enabled=True)
            with patch("scripts.wishlist_store.MIGRATIONS", MIGRATIONS[:9]):
                domain = Wishlist(path, **settings)
            try:
                request = {"protocol_version": 1, "request_id": uuid4().hex, "operation": "web.add",
                           "arguments": {"url": "https://www.momenti.cz/synthetic"}}
                entry = WebApplication(domain).handle(request)
                self.assertTrue(entry["committed"])
                collection = Collection(domain)
                admission = collection.handle({"protocol_version": 1, "operation": "collection.claim",
                                               "claim_id": uuid4().hex})
                result = collection.handle({"protocol_version": 1, "operation": "collection.complete",
                                            "job": admission["job"], "result": SUCCESS})
                self.assertEqual(result["code"], "ok")
                db = domain.store.db
                offer = dict(db.execute("SELECT * FROM offers").fetchone())
                job = dict(db.execute("SELECT * FROM collection_jobs").fetchone())
                observation = dict(db.execute("SELECT * FROM observations").fetchone())
            finally:
                domain.close()
            domain = Wishlist(path, **settings)
            try:
                db = domain.store.db
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], len(MIGRATIONS))
                self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
                self.assertEqual(dict(db.execute("SELECT * FROM offers").fetchone()),
                                 offer | {"is_primary": 1, "disabled_at": None, "verified_gtin": None})
                self.assertEqual(dict(db.execute("SELECT * FROM collection_jobs").fetchone()), job)
                self.assertEqual(dict(db.execute("SELECT * FROM observations").fetchone()), observation)
                self.assertEqual(db.execute("SELECT count(*) FROM offer_search_jobs").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM price_watches").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM price_alerts").fetchone()[0], 0)
            finally:
                domain.close()

    def test_schema_eleven_preserves_price_watch_and_outbox_state(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "state"
            settings = {"bot_id": BOT, "owner_id": OWNER, "web_enabled": True}
            with patch("scripts.wishlist_store.MIGRATIONS", MIGRATIONS[:11]):
                original = Wishlist(path, **settings)
                try:
                    result = WebApplication(original).handle({"protocol_version": 1, "operation": "web.add",
                        "request_id": uuid4().hex, "arguments": {"url": "https://www.momenti.cz/synthetic/"}})
                    entry_id = result["data"]["entry"]["entry_id"]
                    db = original.store.db
                    db.execute("INSERT INTO price_watches VALUES (?,?,90000,0)", (entry_id, OWNER))
                    db.execute("""INSERT INTO price_alerts VALUES
                        (41,?,?, '2026-11-18T12:00:00Z','Synthetic','www.momenti.cz',85000,90000,
                        '2026-11-18T12:00:01Z','sending','2026-11-18T12:01:00Z',?)""",
                               (entry_id, OWNER, "b" * 32))
                    alert = dict(db.execute("SELECT * FROM price_alerts").fetchone())
                finally:
                    original.close()
            current = Wishlist(path, **settings)
            try:
                db = current.store.db
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], len(MIGRATIONS))
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
                self.assertEqual(dict(db.execute("SELECT * FROM price_alerts").fetchone()),
                                 alert | {"kind": "price", "previous_price_cents": None})
                self.assertEqual(tuple(db.execute("SELECT target_cents,armed FROM price_watches").fetchone()), (90000, 0))
                self.assertEqual(db.execute("SELECT count(*) FROM restock_watches").fetchone()[0], 0)
            finally:
                current.close()

    def test_web_upgrade_resume_intent_keeps_timer_and_writers_after_restart(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            journal = PauseJournal(root, WEB_UPGRADE_UNITS)
            journal.arm()
            after_restart = PauseJournal(root)
            self.assertTrue(after_restart.pending())
            self.assertEqual(after_restart.units, WEB_UPGRADE_UNITS)
            after_restart.disarm()
            self.assertFalse(after_restart.pending())

    def test_enabling_web_converts_old_pause_without_discarding_entry_or_purchase(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'state'
            legacy = Wishlist(path, bot_id=BOT, owner_id=OWNER)
            application = TelegramApplication(legacy)
            def event(text, identity):
                return {"bot_id":BOT,"user_id":OWNER,"chat_id":OWNER,"chat_type":"private","is_bot":False,"edited":False,"message_id":identity,"text":text}
            application.handle(event('https://shop.example.com/legacy','1'))
            row = legacy.store.db.execute('SELECT * FROM clarifications').fetchone()
            application.handle(event('wl dopln '+row['token']+' pro mě opakovaně','2'))
            application.handle(event('wl koupeno #1','3'))
            before = legacy.store.db.execute('SELECT * FROM entries').fetchone()
            self.assertEqual(before['state'],'paused')
            old_deadline=before['paused_until']
            legacy.close()
            current=Wishlist(path,bot_id=BOT,owner_id=OWNER,web_enabled=True)
            try:
                row=current.store.db.execute('SELECT * FROM entries').fetchone()
                self.assertEqual(row['state'],'active')
                self.assertEqual(row['notifications_muted_until'],old_deadline)
                purchase=current.store.db.execute('SELECT * FROM purchases').fetchone()
                self.assertIsNone(purchase['unit_price'])
                self.assertEqual(row['entry_id'],before['entry_id'])
            finally:
                current.close()
