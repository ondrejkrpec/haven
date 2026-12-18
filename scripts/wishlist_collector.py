"""W3 bounded oneshot scheduler client. No SQLite, model, login or Telegram access."""

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import signal
import sys
from uuid import uuid4

from scripts import wishlist_alza_history as alza_history
from scripts.wishlist_collection import FABINI_ADAPTER, JOB_KEYS, ROBOROCK_ADAPTER, VILGAIN_ADAPTER, validate_result
from scripts.wishlist_fetch import failure
from scripts.wishlist_media import FABINI, IMAGE_FRAME_LIMIT, ROBOROCK
from scripts.wishlist_protocol import MAX_FRAME, close_writer, decode, peer_uid, read_frame, write_frame
from scripts.wishlist_socket import PeerServer, socket_path


SHOPIFY_BROWSERS = {ROBOROCK_ADAPTER: ("roborock_browser", ROBOROCK), FABINI_ADAPTER: ("fabini_browser", FABINI)}


class CollectionServer(PeerServer):
    def __init__(self, domain, path, *, alza_history_enabled=False, **kwargs):
        from scripts.wishlist_collection import Collection
        self.collection = Collection(domain, alza_history_enabled=alza_history_enabled)
        super().__init__(path, **kwargs)

    async def respond(self, request):
        return self.collection.handle(request)


def validate_endpoint(config):
    if (not isinstance(config, dict) or not {"socket", "service_uid"} <= set(config)
            or set(config) - {"socket", "service_uid", "browser", "vilgain_browser", "roborock_browser", "fabini_browser", "alza_stock_browser"}
            or type(config["service_uid"]) is not int or not 1 <= config["service_uid"] < 2**31):
        raise ValueError("collector_endpoint")
    socket_path(config["socket"])
    for key in ("browser", "vilgain_browser", "roborock_browser", "fabini_browser", "alza_stock_browser"):
        if key not in config:
            continue
        browser = config[key]
        if not isinstance(browser, dict) or set(browser) != {"socket", "service_uid"}:
            raise ValueError("collector_browser_endpoint")
        validate_endpoint(browser)
        if browser["socket"] == config["socket"] or browser["service_uid"] == config["service_uid"]:
            raise ValueError("collector_browser_separation")
    return config


def vilgain_needs_browser(result):
    return result["http_status"] == 202 and not result["retry_after"]


async def request(endpoint, message, *, timeout=5):
    writer = None
    try:
        async with asyncio.timeout(timeout):
            reader, writer = await asyncio.open_unix_connection(endpoint["socket"], limit=MAX_FRAME)
            if peer_uid(writer.get_extra_info("socket")) != endpoint["service_uid"]:
                raise PermissionError("collector_server_identity")
            await write_frame(writer, message)
            return await read_frame(reader)
    finally:
        if writer is not None:
            await close_writer(writer)


async def run_fetch(admission, *, timeout=40):
    job, url = admission["job"], admission["url"]
    if (set(job) != JOB_KEYS or hashlib.sha256(url.encode()).hexdigest() != job["url_sha256"]):
        raise ValueError("collector_admission")
    return await run_fetch_process({"url": url, "job": job}, timeout=timeout)


async def run_fetch_process(payload, *, timeout, preview=False, identify=False):
    mode = "--identify" if identify else "--preview" if preview else None
    result = await fetch_process(payload, timeout=timeout, mode=mode)
    preview_fields = {"variant_url", "variants"} if mode else set()
    if identify:
        preview_fields.add("gtin")
    validate_result({key: value for key, value in result.items() if key not in preview_fields})
    return result


async def run_image_process(payload, *, timeout):
    return await fetch_process(payload, timeout=timeout, mode="--image", output_limit=IMAGE_FRAME_LIMIT)


async def fetch_process(payload, *, timeout, mode=None, output_limit=MAX_FRAME):
    # Clean environment, fixed executable/module, no shell; OS isolation is supplied by the unit.
    environment = {"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1"}
    if "PYTHONPATH" in os.environ:
        environment["PYTHONPATH"] = os.environ["PYTHONPATH"]
    arguments = (mode,) if mode else ()
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-B", "-m", "scripts.wishlist_fetch", *arguments, env=environment,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True)
    try:
        async with asyncio.timeout(timeout):
            output, _ = await process.communicate(json.dumps(payload).encode())
        if process.returncode != 0:
            return failure("network_failed")
        return decode(output, limit=output_limit)
    except TimeoutError:
        return failure("fetch_timeout")
    finally:
        if process.returncode is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await process.communicate()


async def with_alza_stock(endpoint, url, result):
    if endpoint is None or result["status"] != "ok":
        return result
    try:
        stock = await request(endpoint, {"protocol_version": 1, "operation": alza_history.STOCK_OPERATION,
                                         "url": url}, timeout=14)
        alza_history.validate_stock(stock)
    except (OSError, EOFError, ValueError, TimeoutError):
        return result
    if stock["availability"] == "unknown":
        return result
    return result | {"offer": result["offer"] | {"availability": stock["availability"]}}


async def collect(endpoint, *, maximum=20, fetcher=run_fetch):
    completed = 0
    for _ in range(maximum):
        admission = await request(endpoint, {"protocol_version": 1, "operation": "collection.claim", "claim_id": uuid4().hex})
        if admission.get("code") == "idle":
            break
        if admission.get("code") != "ok":
            raise ValueError("collector_claim_failed")
        adapter = admission["job"]["adapter"]
        key, shop = SHOPIFY_BROWSERS.get(adapter, (None, None))
        if "browser" in endpoint and adapter == "alza-public-price-v1":
            result = await request(endpoint["browser"], {"protocol_version": 1, "operation": "browser.fetch",
                "url": admission["url"], "job": admission["job"]}, timeout=70)
            validate_result(result)
        elif key in endpoint:
            try:
                result = await request(endpoint[key], {"protocol_version": 1, "operation": "browser.fetch",
                    "url": admission["url"], "job": admission["job"]}, timeout=18)
                validate_result(result, shop=shop)
            except (OSError, EOFError, ValueError, TimeoutError):
                result = failure("network_failed")
        else:
            result = await fetcher(admission)
            if adapter == alza_history.ADAPTER:
                result = await with_alza_stock(endpoint.get("alza_stock_browser"), admission["url"], result)
            if ("vilgain_browser" in endpoint and admission["job"]["adapter"] == VILGAIN_ADAPTER
                    and vilgain_needs_browser(result)):
                try:
                    candidate = await request(endpoint["vilgain_browser"], {"protocol_version": 1,
                        "operation": "browser.fetch", "url": admission["url"], "job": admission["job"]}, timeout=70)
                    validate_result(candidate, shop="vilgain.cz")
                    result = candidate
                except (OSError, EOFError, ValueError, TimeoutError):
                    pass  # Keep the direct result and complete the existing lease.
        response = await request(endpoint, {"protocol_version": 1, "operation": "collection.complete",
                                            "job": admission["job"], "result": result})
        # Network reads have no purchase side effects. Lost completions reconcile by lease expiry.
        if response.get("code") not in ("ok", "stale"):
            raise ValueError("collector_completion_failed")
        completed += 1
        print(json.dumps({"service": "wishlist-collector", "job_id": admission["job"]["job_id"],
                          "result": result["status"], "reason": result["reason"],
                          "admission": response["code"]}), flush=True)
    return completed


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        with args.config.open("rb") as stream:
            endpoint = validate_endpoint(decode(stream.read(MAX_FRAME + 1)))
        asyncio.run(collect(endpoint))
    except Exception:
        print('{"service":"wishlist-collector","result":"failed","reason":"collection_unavailable"}', flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
