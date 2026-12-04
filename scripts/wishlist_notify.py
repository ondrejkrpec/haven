"""The coordinator identity delivers stored wishlist alerts to the owner via Nora."""

import argparse
import json
import re
import time
from urllib.error import HTTPError

from scripts.telegram_runtime import read_token, rpc
from scripts.wishlist_web_gateway import exchange, validate_origin

POLL_SECONDS = 15
INGRESS = "/run/haven-wishlist/ingress.sock"


def money(cents):
    whole, fraction = divmod(cents, 100)
    return f"{whole:,}".replace(",", "\u00a0") + (f",{fraction:02d}" if fraction else "") + "\u00a0Kč"


def send(token, owner, origin, alert, *, call=rpc):
    if (not re.fullmatch(r"[1-9][0-9]{0,15}", owner)
            or not re.fullmatch(r"wi_[a-f0-9]{32}", alert["entry_id"])):
        raise ValueError("notification_identity")
    try:
        if alert.get("kind") == "restock":
            message = f"Znovu skladem na {alert['shop'].removeprefix('www.')}."
        else:
            price, previous = alert["price_cents"], alert.get("previous_price_cents")
            message = (f"Cena klesla o {money(previous - price)} na {money(price)}." if previous is not None and previous > price
                       else f"Cena dosáhla cíle · {money(price)}")
        result = call(token, "sendMessage", chat_id=int(owner), link_preview_options={"is_disabled": True},
                      text=f"{alert['label']}\n{message}\n{origin}/wishlist/items/{alert['entry_id']}")
        if type(result["message_id"]) is int and result["chat"]["id"] == int(owner):
            return "sent", 0
    except HTTPError as error:
        with error:
            if error.code == 429:
                try:
                    delay = json.loads(error.read(8192))["parameters"]["retry_after"]
                except (KeyError, TypeError, ValueError, OSError):
                    delay = 60
                return "pending", min(86400, max(1, delay)) if type(delay) is int else 60
            if error.code in (400, 401, 403, 404):
                return "failed", 0
    except (OSError, TypeError, KeyError, ValueError, RuntimeError):
        pass
    return "uncertain", 0


def deliver_once(connect, token, origin, *, call=rpc):
    claim = connect({"protocol_version": 1, "operation": "notification.claim"})
    if claim["code"] != "ok":
        return False
    if token.split(":", 1)[0] != claim["bot_id"]:
        status, delay = "failed", 0
    else:
        status, delay = send(token, claim["owner_id"], origin, claim["alert"], call=call)
    result = connect({"protocol_version": 1, "operation": "notification.finish", "id": claim["alert"]["id"],
                      "attempt": claim["attempt"], "status": status, "retry_after": delay})
    if status in ("failed", "uncertain") or result["code"] != "ok":
        print("wishlist_telegram_delivery=" + (status if result["code"] == "ok" else "unconfirmed"), flush=True)
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--service-uid", type=int, required=True)
    parser.add_argument("--origin", required=True)
    args = parser.parse_args(argv)
    try:
        origin = validate_origin(args.origin)
        token = read_token()
        if not 0 < args.service_uid < 2**31:
            raise ValueError("notification_service_uid")
    except Exception:
        print("wishlist_telegram_configuration_invalid", flush=True)
        return 78
    endpoint = {"socket": INGRESS, "service_uid": args.service_uid}
    while True:
        try:
            worked = deliver_once(lambda request: exchange(endpoint, request), token, origin)
        except (KeyError, TypeError, ValueError, OSError):
            worked = False
        time.sleep(1 if worked else POLL_SECONDS)


if __name__ == "__main__":
    raise SystemExit(main())
