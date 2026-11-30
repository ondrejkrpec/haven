"""W2 Linux local service. Explicit configuration; no network fetches or Telegram poller."""

import argparse
import asyncio
import os
from pathlib import Path
import re
import signal
import stat

from scripts.wishlist_domain import IngressContext, Wishlist
from scripts.wishlist_protocol import MAX_FRAME, decode
from scripts.wishlist_socket import PeerServer, private_directory, socket_path
from scripts.wishlist_telegram import TelegramApplication


def validate_settings(settings):
    if (not isinstance(settings, dict) or not {"socket", "service_uid", "bot_id"} <= set(settings)
            or set(settings) - {"socket", "service_uid", "bot_id", "natural_language"}
            or ("natural_language" in settings and type(settings["natural_language"]) is not bool)
            or type(settings["service_uid"]) is not int or not 1 <= settings["service_uid"] <= 2**31 - 1
            or not isinstance(settings["bot_id"], str)
            or not re.fullmatch(r"[1-9][0-9]{0,19}", settings["bot_id"])):
        raise ValueError("wishlist_settings")
    socket_path(settings["socket"])
    return dict(settings)


def load_service_config(path):
    with path.open("rb") as stream:
        config = decode(stream.read(MAX_FRAME + 1))
    keys = {"schema_version", "database", "socket", "socket_gid", "ingress_uid", "bot_id", "owner_id", "timezone"}
    if not keys <= set(config) or set(config) - keys - {"language", "collector", "web"} or type(config["schema_version"]) is not int or config["schema_version"] != 1:
        raise ValueError("service_config")
    validate_settings({"socket": config["socket"], "service_uid": config["ingress_uid"], "bot_id": config["bot_id"]})
    if type(config["socket_gid"]) is not int or not 1 <= config["socket_gid"] <= 2**31 - 1:
        raise ValueError("socket_group")
    database = Path(config["database"])
    if not database.is_absolute() or database.resolve() != database:
        raise ValueError("database_path")
    if "language" in config:
        from scripts.wishlist_interpreter import validate_language_settings
        settings = validate_language_settings(config["language"])
        if settings["service_uid"] in (os.geteuid(), config["ingress_uid"]):
            raise ValueError("language_identity_must_be_separate")
    if "collector" in config:
        collector = config["collector"]
        if (not isinstance(collector, dict) or not {"socket", "socket_gid", "client_uid"} <= set(collector)
                or set(collector) - {"socket", "socket_gid", "client_uid", "alza_history"}
                or type(collector.get("alza_history", False)) is not bool
                or any(type(collector[key]) is not int or not 1 <= collector[key] < 2**31
                       for key in ("socket_gid", "client_uid"))
                or collector["client_uid"] in (os.geteuid(), config["ingress_uid"],
                                               config.get("language", {}).get("service_uid"))
                or collector["socket_gid"] == config["socket_gid"]
                or collector["socket_gid"] == config.get("language", {}).get("socket_gid")):
            raise ValueError("collector_identity_must_be_separate")
        collector_path = socket_path(collector["socket"])
        if collector_path.parent == socket_path(config["socket"]).parent:
            raise ValueError("collector_directory_must_be_separate")
        if "language" in config and collector_path.parent == socket_path(config["language"]["socket"]).parent:
            raise ValueError("collector_directory_must_be_separate")
    if "web" in config:
        web = config["web"]
        if (not isinstance(web, dict) or set(web) != {"socket", "socket_gid", "client_uid"}
                or any(type(web[key]) is not int or not 1 <= web[key] < 2**31 for key in ("socket_gid", "client_uid"))
                or web["client_uid"] in (os.geteuid(), config["ingress_uid"], config.get("language", {}).get("service_uid"), config.get("collector", {}).get("client_uid"))
                or web["socket_gid"] in (config["socket_gid"], config.get("collector", {}).get("socket_gid"))):
            raise ValueError("web_identity_must_be_separate")
        parent = socket_path(web["socket"]).parent
        if parent in [socket_path(c["socket"]).parent for c in [config, config.get("collector", config), config.get("language", config)]]:
            raise ValueError("web_directory_must_be_separate")
    return config


def private_database(path):
    private_directory(path.parent, uid=os.geteuid())
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(descriptor)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
            raise ValueError("private_database_required")
    finally:
        os.close(descriptor)


class Server(PeerServer):
    def __init__(self, domain, path, *, ingress_uid, language=None, **kwargs):
        self.domain = domain
        self.application = TelegramApplication(domain)
        self.language = language
        if language is not None:
            from scripts.wishlist_language import LanguageFlow
            self.language = LanguageFlow(domain, self.application, language)
            kwargs.setdefault("deadline", 24)
        super().__init__(path, ingress_uid=ingress_uid, **kwargs)

    async def respond(self, request):
        result = await self._respond(request)
        if result.get("committed") and self.domain.collection_wakeup:
            self.domain.collection_wakeup()
        return result

    async def _respond(self, request):
        if request.get("operation") in ("notification.claim", "notification.finish"):
            from scripts.wishlist_price_watch import telegram_request
            return telegram_request(self.domain, request)
        if set(request) == {"protocol_version", "operation", "event"}:
            if type(request["protocol_version"]) is not int or request["protocol_version"] != 1:
                return self.domain.response(None, "invalid_request")
            if request["operation"] != "telegram.message":
                return self.domain.response(None, "denied")
            if self.language is not None:
                return await self.language.handle(request["event"])
            return self.application.handle(request["event"])
        source = request.get("source", {})
        context = IngressContext(self.domain.bot_id, source.get("user_id"), source.get("chat_id"),
                                 source.get("message_id"), source.get("text_sha256"),
                                 source.get("platform")) if isinstance(source, dict) else None
        return self.domain.handle(request, context)


async def serve(config):
    path = Path(config["database"])
    private_database(path)
    domain = Wishlist(path, bot_id=config["bot_id"], owner_id=config["owner_id"], timezone=config["timezone"], web_enabled="web" in config)
    server = Server(domain, config["socket"], ingress_uid=config["ingress_uid"], socket_gid=config["socket_gid"],
                    language=config.get("language"))
    collection_server = None
    web_server = None
    maintenance = None
    stopped = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stopped.set)
    try:
        if "collector" in config:
            from scripts.wishlist_collector import CollectionServer
            settings = config["collector"]
            directory = socket_path(settings["socket"]).parent
            private_directory(directory, uid=os.geteuid(), socket_directory=True)
            os.chown(directory, -1, settings["socket_gid"])
            collection_server = CollectionServer(domain, settings["socket"], ingress_uid=settings["client_uid"],
                                                 socket_gid=settings["socket_gid"],
                                                 alza_history_enabled=settings.get("alza_history", False))
            await collection_server.start()
        if "web" in config:
            from scripts.wishlist_web_domain import WebServer
            settings = config["web"]
            directory = socket_path(settings["socket"]).parent
            private_directory(directory, uid=os.geteuid(), socket_directory=True)
            os.chown(directory, -1, settings["socket_gid"])
            web_server = WebServer(domain, settings["socket"], ingress_uid=settings["client_uid"], socket_gid=settings["socket_gid"])
            await web_server.start()
            if "collector" in config:
                signal_file = socket_path(config["collector"]["socket"]).with_name("refresh")
                domain.collection_wakeup = signal_file.touch
        await server.start()
        maintenance = asyncio.create_task(retain(domain, stopped))
        print('{"result":"ready","service":"wishlist"}', flush=True)
        await stopped.wait()
    finally:
        stopped.set()
        if maintenance is not None:
            await maintenance
        await server.close()
        if collection_server is not None:
            await collection_server.close()
        if web_server is not None:
            await web_server.close()
        domain.close()


async def retain(domain, stopped):
    from scripts.wishlist_retention import compact
    while not stopped.is_set():
        try:
            compact(domain)
        except Exception:
            # Failure remains visible as stale retention evidence; no payloads
            # or SQLite exceptions enter the service journal.
            print('{"service":"wishlist","code":"retention_failed"}', flush=True)
        try:
            await asyncio.wait_for(stopped.wait(), timeout=3600)
        except TimeoutError:
            pass


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        os.umask(0o077)
        asyncio.run(serve(load_service_config(args.config)))
    except Exception:
        print('{"result":"failed","code":"wishlist_service_failed"}', flush=True)
        return 78
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
