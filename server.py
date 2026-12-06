"""Accept authenticated Telegram updates and dispatch bounded media work."""

import asyncio
import ctypes
import hmac
import logging
import os
import re
import shutil
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web

from bot import Bot, Telegram, TelegramError

LOG = logging.getLogger("clipfetch")
WEBHOOK_PATH = "/telegram/webhook"
SECRET_HEADER = "X-Telegram-Bot-Api-Secret-Token"
DELIVERY_TTL = 24 * 60 * 60
DELIVERY_LIMIT = 2048
REQUEST_LIMIT = 64 * 1024


@dataclass(frozen=True)
class Config:
    token: str = field(repr=False)
    webhook_secret: str = field(repr=False)
    webhook_url: str
    user_id: int
    port: int
    temp_root: Path

    @classmethod
    def from_environment(cls):
        token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
        if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]{20,}", token):
            raise ValueError("Set TELEGRAM_BOT_TOKEN in Render.")
        seed = os.environ.get("TELEGRAM_WEBHOOK_SECRET_SEED", "")
        if len(seed) < 32:
            raise ValueError(
                "Set a random TELEGRAM_WEBHOOK_SECRET_SEED of at least 32 characters."
            )
        secret = hmac.digest(
            seed.encode(), b"clipfetch-telegram-webhook-v1", "sha256"
        ).hex()
        url = urlsplit(os.environ.get("RENDER_EXTERNAL_URL", ""))
        if (
            url.scheme != "https"
            or not re.fullmatch(r"[a-z0-9-]+\.onrender\.com", url.netloc)
            or url.path not in {"", "/"}
            or url.query
            or url.fragment
        ):
            raise ValueError(
                "RENDER_EXTERNAL_URL must be this service's HTTPS onrender.com origin."
            )
        raw_id = os.environ.get("TELEGRAM_ALLOWED_IDS", "")
        if not re.fullmatch(r"[1-9][0-9]{0,15}", raw_id):
            raise ValueError(
                "Set TELEGRAM_ALLOWED_IDS to one numeric Telegram user ID."
            )
        port = os.environ.get("PORT", "10000")
        if not port.isdecimal() or not 1 <= int(port) <= 65535:
            raise ValueError("PORT must be a valid TCP port.")
        return cls(
            token,
            secret,
            f"{url.scheme}://{url.netloc}{WEBHOOK_PATH}",
            int(raw_id),
            int(port),
            Path("/tmp/clipfetch-media"),
        )


def prepare_temp(directory):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink() or directory.stat().st_uid != os.getuid():
        raise ValueError("The media temporary directory must be owned by the bot.")
    directory.chmod(0o700)
    for entry in directory.glob("job-*"):
        if entry.is_symlink() or entry.is_file():
            entry.unlink()
        elif entry.is_dir():
            shutil.rmtree(entry)


class Deliveries:
    def __init__(self):
        self.completed = OrderedDict()
        # Telegram is configured to deliver one update at a time. This also
        # bounds work during retries or overlapping deployments.
        self.current = None

    def reserve(self, update_id):
        now = time.monotonic()
        while (
            self.completed and next(iter(self.completed.values())) <= now - DELIVERY_TTL
        ):
            self.completed.popitem(last=False)
        if update_id in self.completed:
            return 200
        if self.current is not None:
            return 503
        self.current = update_id
        return None

    def finish(self, update_id, succeeded):
        self.current = None
        if succeeded:
            self.completed[update_id] = time.monotonic()
            if len(self.completed) > DELIVERY_LIMIT:
                self.completed.popitem(last=False)


async def register_webhook(api, config):
    payload = {
        "url": config.webhook_url,
        "secret_token": config.webhook_secret,
        "max_connections": 1,
        "allowed_updates": ["message", "callback_query"],
        "drop_pending_updates": False,
    }
    delay = 2
    while True:
        try:
            await api.request("setWebhook", payload)
            LOG.info("Telegram webhook registered.")
            return
        except TelegramError as error:
            if error.code in {400, 401, 403, 404}:
                LOG.error(
                    "Telegram refused webhook registration (%s). Check the bot token and service URL.",
                    error.code,
                )
                return
            LOG.warning("Telegram webhook registration will retry (%s).", error.code)
            await asyncio.sleep(max(delay, error.retry_after))
            delay = min(delay * 2, 60)


def create_app(config, *, api_factory=Telegram, register=True):
    app = web.Application(client_max_size=REQUEST_LIMIT)
    deliveries = Deliveries()
    service = None

    async def lifecycle(_app):
        nonlocal service
        prepare_temp(config.temp_root)
        async with aiohttp.ClientSession(trust_env=False) as session:
            api = api_factory(session, config.token)
            service = Bot(api, {config.user_id}, temp_root=config.temp_root)
            registration = (
                asyncio.create_task(register_webhook(api, config)) if register else None
            )
            try:
                yield
            finally:
                if registration:
                    registration.cancel()
                    await asyncio.gather(registration, return_exceptions=True)
                await service.stop()

    async def shutting_down(_app):
        service.stopping = True

    async def health(_request):
        # Telegram outages must not cause Render to restart an otherwise healthy bot.
        return web.Response(text="ok\n", status=503 if service.stopping else 200)

    async def webhook(request):
        header = request.headers.getall(SECRET_HEADER, [])
        if len(header) != 1 or not hmac.compare_digest(
            header[0].encode(), config.webhook_secret.encode()
        ):
            return web.Response(status=403)
        if service.stopping:
            return web.Response(status=503)
        if request.content_type != "application/json":
            return web.Response(status=415)
        if request.headers.get("Content-Encoding", "identity").lower() != "identity":
            return web.Response(status=415)
        try:
            async with asyncio.timeout(3):
                update = await request.json()
        except (ValueError, TimeoutError):
            return web.Response(status=400)
        if (
            not isinstance(update, dict)
            or type(update.get("update_id")) is not int
            or update["update_id"] < 0
            or any(
                key in update and not isinstance(update[key], dict)
                for key in ("message", "callback_query")
            )
        ):
            return web.Response(status=400)
        update_id = update["update_id"]
        if (status := deliveries.reserve(update_id)) is not None:
            return web.Response(status=status)
        succeeded = False
        try:
            # Bot.handle returns after menu work or scheduling the download.
            # Neither downloading nor uploading holds the webhook connection open.
            await service.handle(update)
            succeeded = True
            return web.Response(status=200)
        except TelegramError as error:
            if error.code in {0, 429} or error.code >= 500:
                return web.Response(status=503)
            # For example, a callback that expired while Render was waking up.
            succeeded = True
            return web.Response(status=200)
        finally:
            deliveries.finish(update_id, succeeded)

    app.cleanup_ctx.append(lifecycle)
    app.on_shutdown.append(shutting_down)
    app.router.add_get("/healthz", health)
    app.router.add_post(WEBHOOK_PATH, webhook)
    return app


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        os.umask(0o077)
        config = Config.from_environment()
        if not all(shutil.which(binary) for binary in ("deno", "ffmpeg", "ffprobe")):
            raise ValueError("Deno and FFmpeg must be installed.")
        # Prevent a same-user media subprocess from reading the server's /proc environment.
        if ctypes.CDLL(None, use_errno=True).prctl(4, 0, 0, 0, 0):
            raise ValueError("Could not protect the bot process environment.")
    except ValueError as error:
        LOG.error("%s", error)
        return 78
    web.run_app(
        create_app(config),
        host="0.0.0.0",
        port=config.port,
        access_log=None,
        shutdown_timeout=8,
        print=None,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
