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

import aiohttp
from aiohttp import web

from bot import Bot, Telegram, TelegramError

LOG = logging.getLogger("clipfetch")
WEBHOOK_PATH = "/telegram/webhook"
SECRET_HEADER = "X-Telegram-Bot-Api-Secret-Token"
DELIVERY_TTL = 24 * 60 * 60
DELIVERY_LIMIT = 2048
REQUEST_LIMIT = 64 * 1024
WEBHOOK_UPDATES = ("message", "callback_query")


@dataclass(frozen=True)
class Config:
    token: str = field(repr=False)
    webhook_secret: str = field(repr=False)
    webhook_url: str
    allowed_ids: frozenset[int] | None
    port: int
    temp_root: Path
    revision: str = ""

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
        origin = os.environ.get("RENDER_EXTERNAL_URL", "")
        if not re.fullmatch(r"https://[a-z0-9-]+\.onrender\.com/?", origin):
            raise ValueError(
                "RENDER_EXTERNAL_URL must be this service's HTTPS onrender.com origin."
            )
        raw_allowlist = os.environ.get("TELEGRAM_ALLOWED_IDS", "").strip()
        if raw_allowlist == "*":
            allowed_ids = None
        else:
            items = [item.strip() for item in raw_allowlist.split(",")]
            if len(items) > 32 or not all(
                re.fullmatch(r"[1-9][0-9]{0,15}", item) for item in items
            ):
                raise ValueError(
                    "Set TELEGRAM_ALLOWED_IDS to approved numeric IDs or * to allow any private chat."
                )
            allowed_ids = frozenset(map(int, items))
        port = os.environ.get("PORT", "10000")
        if not port.isdecimal() or not 1 <= int(port) <= 65535:
            raise ValueError("PORT must be a valid TCP port.")
        revision = os.environ.get("RENDER_GIT_COMMIT", "")
        return cls(
            token,
            secret,
            origin.rstrip("/") + WEBHOOK_PATH,
            allowed_ids,
            int(port),
            Path("/tmp/clipfetch-media"),
            revision[:12] if re.fullmatch(r"[0-9a-f]{40}", revision) else "",
        )


@dataclass
class WebhookStatus:
    configuration: str = "checking"
    delivery: str = "unknown"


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
        "allowed_updates": list(WEBHOOK_UPDATES),
        "drop_pending_updates": False,
    }
    delay = 2
    while True:
        try:
            if await api.request("setWebhook", payload) is not True:
                raise TelegramError(0, reason="invalid_registration_response")
            LOG.info("Telegram webhook registered.")
            return True
        except TelegramError as error:
            if error.code in {400, 401, 403, 404}:
                LOG.error(
                    "Telegram refused webhook registration (%s). Check the bot token and service URL.",
                    error.code,
                )
                return False
            LOG.warning("Telegram webhook registration will retry (%s).", error.code)
            await asyncio.sleep(max(delay, error.retry_after))
            delay = min(delay * 2, 60)


def delivery_error_label(raw):
    if not isinstance(raw, str) or not raw:
        return "none"
    if match := re.search(
        r"wrong response from the webhook:\s*([345][0-9]{2})\b", raw, re.IGNORECASE
    ):
        return f"http_{match[1]}"
    value = raw.lower()
    for phrase, label in (
        ("timed out", "timeout"),
        ("timeout", "timeout"),
        ("certificate", "tls_error"),
        ("ssl", "tls_error"),
        ("resolve", "dns_error"),
        ("connection refused", "connection_refused"),
    ):
        if phrase in value:
            return label
    return "other"


async def check_webhook_info(api, config, status):
    try:
        info = await api.request("getWebhookInfo", {})
    except TelegramError as error:
        LOG.warning("telegram_webhook_status outcome=unavailable code=%s", error.code)
        return
    if not isinstance(info, dict):
        LOG.warning("telegram_webhook_status outcome=invalid_response")
        return
    fields = [
        info.get(key)
        for key in ("pending_update_count", "last_error_date", "max_connections")
    ]
    pending, last_error_at, connections = [
        item if type(item) is int else None for item in fields
    ]
    allowed = info.get("allowed_updates")
    url_matches = info.get("url") == config.webhook_url
    subscriptions_match = isinstance(allowed, list) and {
        item for item in allowed if isinstance(item, str)
    } == set(WEBHOOK_UPDATES)
    status.configuration = (
        "verified"
        if url_matches and subscriptions_match and connections == 1
        else "mismatch"
    )
    delivery_error = delivery_error_label(info.get("last_error_message"))
    # Telegram may retain an older error after delivery recovers.
    recent_error = last_error_at is not None and time.time() - last_error_at <= 300
    status.delivery = (
        "recent_error_reported" if recent_error else "no_recent_error_reported"
    )
    LOG.info(
        "telegram_webhook_status url_matches=%s subscriptions_match=%s max_connections=%s "
        "pending=%s last_error=%s last_error_at=%s",
        url_matches,
        subscriptions_match,
        connections,
        pending,
        delivery_error,
        last_error_at,
    )


async def configure_webhook(api, config, status):
    if not await register_webhook(api, config):
        status.configuration = "registration_failed"
        return
    try:
        identity = await api.request("getMe", {})
    except TelegramError as error:
        LOG.warning("telegram_bot_identity outcome=unavailable code=%s", error.code)
    else:
        username = identity.get("username", "") if isinstance(identity, dict) else ""
        if isinstance(username, str) and re.fullmatch(r"[A-Za-z0-9_]{5,32}", username):
            LOG.info("telegram_bot_identity username=@%s", username)
    # Capture both the registration state and deliveries during the initial wake-up.
    for delay in (0, 15, 45):
        if delay:
            await asyncio.sleep(delay)
        await check_webhook_info(api, config, status)


def create_app(config, *, api_factory=Telegram, register=True):
    app = web.Application(client_max_size=REQUEST_LIMIT)
    deliveries = Deliveries()
    status = WebhookStatus()
    service = None
    last_rejection = float("-inf")

    async def lifecycle(_app):
        nonlocal service
        prepare_temp(config.temp_root)
        async with aiohttp.ClientSession(trust_env=False) as session:
            api = api_factory(session, config.token)
            service = Bot(api, config.allowed_ids, temp_root=config.temp_root)
            registration = (
                asyncio.create_task(configure_webhook(api, config, status))
                if register
                else None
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
        headers = {
            "Cache-Control": "no-store",
            "X-ClipFetch-Webhook": status.configuration,
            "X-ClipFetch-Delivery": status.delivery,
        }
        if config.revision:
            headers["X-ClipFetch-Revision"] = config.revision
        return web.Response(
            text="ok\n", headers=headers, status=503 if service.stopping else 200
        )

    async def webhook(request):
        nonlocal last_rejection
        header = request.headers.getall(SECRET_HEADER, [])
        if len(header) != 1 or not hmac.compare_digest(
            header[0].encode(), config.webhook_secret.encode()
        ):
            now = time.monotonic()
            if now - last_rejection >= 60:
                last_rejection = now
                reason = (
                    "missing_secret_header" if not header else "invalid_secret_header"
                )
                LOG.warning("telegram_webhook_rejected reason=%s", reason)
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
        kind = next((key for key in WEBHOOK_UPDATES if key in update), "unsupported")
        if (http_status := deliveries.reserve(update_id)) is not None:
            LOG.info(
                "telegram_webhook_delivery kind=%s outcome=%s",
                kind,
                "duplicate" if http_status == 200 else "busy_retry",
            )
            return web.Response(status=http_status)
        LOG.info("telegram_webhook_received kind=%s", kind)
        succeeded = False
        try:
            # Bot.handle returns after menu work or scheduling the download.
            # Neither downloading nor uploading holds the webhook connection open.
            await service.handle(update)
            succeeded = True
            return web.Response(status=200)
        except TelegramError as error:
            retry = error.code in {0, 429} or error.code >= 500
            LOG.warning(
                "telegram_webhook_processing_error kind=%s code=%s retry=%s",
                kind,
                error.code,
                retry,
            )
            if retry:
                return web.Response(status=503)
            # For example, a callback that expired while Render was waking up.
            succeeded = True
            return web.Response(status=200)
        except Exception as error:  # noqa: BLE001 - The exception text may contain private data.
            LOG.error(
                "telegram_webhook_processing_error kind=%s exception_type=%s retry=True",
                kind,
                type(error).__name__,
            )
            return web.Response(status=503)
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
