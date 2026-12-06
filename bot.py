"""Private Telegram long-polling bot."""

import asyncio
import json
import logging
import os
import re
import secrets
import signal
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

import aiohttp

from media import PLATFORMS, QUALITIES, UPLOAD_LIMIT, normalize_url

ROOT = Path(__file__).resolve().parent
LOG = logging.getLogger("clipfetch")
MENU_TTL = 600
PROGRESS_INTERVAL = 3


class TelegramError(Exception):
    def __init__(self, code, retry_after=0, too_large=False, reason="api_error"):
        super().__init__(f"Telegram error {code}")
        self.code = code
        self.retry_after = retry_after
        self.too_large = too_large
        self.reason = reason


class JobError(Exception):
    pass


class Telegram:
    def __init__(self, session, token):
        self.session = session
        self.base = f"https://api.telegram.org/bot{token}/"

    async def request(self, method, payload, *, form=None, timeout=8):
        try:
            return await self._request(method, payload, form, timeout)
        except TelegramError as error:
            LOG.warning(
                "telegram_api_error method=%s code=%s reason=%s retry_after=%s",
                method,
                error.code,
                error.reason,
                error.retry_after,
            )
            raise

    async def _request(self, method, payload, form, timeout):
        try:
            async with self.session.post(
                self.base + method,
                json=payload if form is None else None,
                data=form,
                timeout=aiohttp.ClientTimeout(total=timeout, sock_connect=6),
                allow_redirects=False,
            ) as response:
                status = response.status
                if status == 413:
                    raise TelegramError(413, too_large=True, reason="file_too_large")
                if status >= 500:
                    raise TelegramError(status, reason="upstream_unavailable")
                try:
                    data = await response.json(content_type=None)
                except (ValueError, UnicodeError):
                    raise TelegramError(
                        status if status >= 400 else 0, reason="invalid_response"
                    ) from None
                if (
                    isinstance(data, dict)
                    and status == 200
                    and data.get("ok") is True
                    and "result" in data
                ):
                    return data["result"]
                if not isinstance(data, dict):
                    raise TelegramError(
                        status if status >= 400 else 0, reason="invalid_response"
                    )

                code = data.get("error_code")
                if type(code) is not int or not 400 <= code < 600:
                    code = status if status >= 400 else 0
                parameters = data.get("parameters")
                retry_after = (
                    parameters.get("retry_after")
                    if isinstance(parameters, dict)
                    else None
                )
                description = data.get("description")
                description = (
                    description.lower() if isinstance(description, str) else ""
                )
                reason = "invalid_response" if not code else "api_error"
                for phrase, label in (
                    ("bot was blocked", "bot_blocked"),
                    ("chat not found", "chat_not_found"),
                    ("query is too old", "callback_expired"),
                    ("message is not modified", "message_unchanged"),
                    ("file is too big", "file_too_large"),
                    ("file is too large", "file_too_large"),
                ):
                    if phrase in description:
                        reason = label
                        break
                raise TelegramError(
                    code,
                    retry_after if type(retry_after) is int and retry_after > 0 else 0,
                    reason == "file_too_large",
                    reason,
                )
        except TimeoutError:
            raise TelegramError(0, reason="timeout") from None
        except (aiohttp.ClientError, ValueError):
            raise TelegramError(0, reason="connection_or_protocol_error") from None

    async def send(self, chat, message, rows=None):
        payload = {"chat_id": chat, "text": message, "protect_content": True}
        if rows:
            payload["reply_markup"] = {"inline_keyboard": rows}
        return await self.request("sendMessage", payload)

    async def edit(self, chat, message_id, message):
        return await self.request(
            "editMessageText",
            {
                "chat_id": chat,
                "message_id": message_id,
                "text": message,
            },
        )

    async def answer(self, query, message=""):
        return await self.request(
            "answerCallbackQuery", {"callback_query_id": query, "text": message}
        )

    async def upload(self, chat, path, choice):
        extension = path.suffix.lower()
        if choice == "audio" and extension in {".mp3", ".m4a"}:
            method, field_name = "sendAudio", "audio"
        elif extension == ".mp4" and choice != "document":
            method, field_name = "sendVideo", "video"
        else:
            method, field_name = "sendDocument", "document"
        with path.open("rb") as media:
            form = aiohttp.FormData()
            form.add_field("chat_id", str(chat))
            form.add_field("protect_content", "true")
            if method == "sendVideo":
                form.add_field("supports_streaming", "true")
            form.add_field(field_name, media, filename=path.name)
            await self.request(method, None, form=form, timeout=160)


@dataclass
class Menu:
    token: str
    platform: str
    url: str
    expires: float = field(default_factory=lambda: time.monotonic() + MENU_TTL)
    message_id: int = 0
    actions: set = field(default_factory=lambda: {"check", "cancel"})


def private_sender(message, sender):
    if not isinstance(message, dict) or not isinstance(sender, dict):
        return None
    chat = message.get("chat", {})
    if not isinstance(chat, dict):
        return None
    if (
        chat.get("type") == "private"
        and chat.get("id") == sender.get("id")
        and not sender.get("is_bot")
    ):
        return chat.get("id")
    return None


def option_label(choice):
    if choice == "audio":
        return "Audio only"
    return f"{choice}p" if int(choice) in QUALITIES else f"Original ({choice}p)"


def button(menu, action, label):
    return {"text": label, "callback_data": f"{menu.token}:{action}"}


async def run_worker(op, url, cwd, runtime, choice=None, on_event=None):
    # Never pass bot credentials, ambient proxy settings, or configuration to media tools.
    env = {key: os.environ[key] for key in ("PATH", "LANG") if key in os.environ}
    env.update(
        HOME=str(cwd),
        TMPDIR=str(cwd),
        XDG_CONFIG_HOME=str(cwd),
        DENO_DIR=str(cwd / "deno"),
        DENO_NO_UPDATE_CHECK="1",
        CLIPFETCH_JS_RUNTIME=runtime,
        MALLOC_ARENA_MAX="2",
        DENO_V8_FLAGS="--max-old-space-size=96",
    )
    args = [sys.executable, str(ROOT / "worker.py"), op, url]
    if choice:
        args.append(choice)
    # Shield subprocess creation so cancellation cannot lose the handle before cleanup.
    spawn = asyncio.create_task(
        asyncio.create_subprocess_exec(
            *args,
            cwd=cwd,
            env=env,
            stderr=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            start_new_session=True,
            limit=16_384,
        )
    )
    proc = None
    try:
        proc = await asyncio.shield(spawn)
        result = {}
        async with asyncio.timeout(60 if op == "inspect" else 240):
            async for line in proc.stdout:
                event = json.loads(line)
                if "progress" in event or "phase" in event:
                    if on_event:
                        on_event(event)
                else:
                    result = event
            code = await proc.wait()
        if code or "error" in result:
            raise JobError(
                result.get("error", "The media job stopped. Try a smaller format.")
            )
        return result
    except TimeoutError:
        raise JobError(
            "The media request timed out. Try a shorter video or retry later."
        ) from None
    finally:
        if proc is None:
            proc = await asyncio.shield(spawn)
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        # Drain after killing the group so a child holding the pipe cannot prevent cleanup.
        await proc.communicate()


class Bot:
    def __init__(self, api, allowed, runtime="deno", temp_root=None):
        self.api = api
        self.allowed = allowed
        self.temp_root = temp_root
        self.runtime = runtime
        self.menus = {}
        self.tasks = {}
        self.stopping = False

    def authorized_private_sender(self, message, sender):
        user = private_sender(message, sender)
        if user is None:
            LOG.info(
                "telegram_authorization result=denied reason=non_private_or_invalid_sender"
            )
        elif user not in self.allowed:
            LOG.info(
                "telegram_authorization result=denied reason=sender_not_allowlisted"
            )
        else:
            LOG.info("telegram_authorization result=allowed")
            return user
        return None

    async def handle(self, update):
        if self.stopping:
            raise TelegramError(503)
        if "callback_query" in update:
            await self.callback(update["callback_query"])
            return
        if "message" not in update:
            LOG.info("telegram_update_ignored reason=unsupported_update")
            return
        message = update["message"]
        user = self.authorized_private_sender(message, message.get("from", {}))
        if user is None:
            return
        if not isinstance(message.get("text"), str):
            LOG.info("telegram_update_ignored reason=non_text_message")
            await self.api.send(user, "Send the video as a link in a text message.")
            return
        value = message["text"].strip()
        command = re.fullmatch(
            r"/(start|help|id)(?:@[A-Za-z0-9_]+)?(?:\s+.*)?",
            value,
            re.IGNORECASE | re.DOTALL,
        )
        action = command[1].lower() if command else None
        if action == "id":
            await self.api.send(user, f"Your Telegram user ID is {user}.")
        elif action in {"start", "help"}:
            await self.api.send(
                user,
                "Send one YouTube, Instagram Reel, or TikTok video link. "
                "Only submit content you own or have permission to download.",
            )
        elif user in self.tasks:
            await self.api.send(user, "You already have a media request running.")
        else:
            try:
                platform, url = normalize_url(value)
            except ValueError:
                await self.api.send(
                    user,
                    "Send one HTTPS link to a YouTube video, Instagram Reel, or TikTok video.",
                )
                return
            menu = Menu(secrets.token_urlsafe(9), platform, url)
            reply = await self.api.send(
                user,
                f"{PLATFORMS[platform][0]} link. Confirm you own this content "
                "or have permission to download it.",
                [
                    [button(menu, "check", "I have permission · check formats")],
                    [button(menu, "cancel", "Cancel")],
                ],
            )
            menu.message_id = reply["message_id"]
            self.menus[user] = menu

    async def callback(self, query):
        message = query.get("message", {})
        user = self.authorized_private_sender(message, query.get("from", {}))
        if user is None:
            return
        if not isinstance(query.get("id"), str):
            LOG.info("telegram_update_ignored reason=invalid_callback")
            return
        data = query.get("data")
        if not isinstance(data, str):
            LOG.info("telegram_update_ignored reason=missing_callback_data")
            return
        menu = self.menus.get(user)
        token, _, action = data.partition(":")
        if (
            not menu
            or token != menu.token
            or time.monotonic() >= menu.expires
            or message.get("message_id") != menu.message_id
            or action not in menu.actions
        ):
            notice = "This menu expired or the bot restarted. Send the link again."
            try:
                await self.api.answer(query["id"], notice)
            except TelegramError as error:
                if error.code != 400:
                    raise
                # A callback can expire before Render finishes waking up.
                await self.api.send(user, notice)
            return
        if user in self.tasks:
            await self.api.answer(query["id"], "Your request is already running.")
            return
        if action == "cancel":
            self.menus.pop(user)
            await self.api.answer(query["id"], "Cancelled.")
            await self.safe(self.api.edit(user, menu.message_id, "Cancelled."))
            return
        if self.tasks:
            await self.api.answer(query["id"], "The bot is busy. Tap again shortly.")
            return
        # Claim the slot before the first await. Double taps cannot start two jobs.
        self.tasks[user] = asyncio.create_task(self.job(user, menu, action))
        await self.safe(self.api.answer(query["id"]))

    async def safe(self, call):
        try:
            return await call
        except TelegramError:
            return None

    async def job(self, user, menu, action):
        status = None
        try:
            status = (
                await self.api.send(
                    user,
                    "Checking available formats…"
                    if action == "check"
                    else "Starting download…",
                )
            )["message_id"]
            with tempfile.TemporaryDirectory(
                prefix="job-", dir=self.temp_root
            ) as temporary:
                cwd = Path(temporary)
                if action == "check":
                    result = await run_worker("inspect", menu.url, cwd, self.runtime)
                    await self.show_options(user, menu, status, result)
                else:
                    await self.deliver(user, menu, action, status, cwd)
        except asyncio.CancelledError:
            if status is not None:
                try:
                    async with asyncio.timeout(2):
                        await self.report(
                            user,
                            status,
                            "Bot restarting. Check for the file, then resend the link if needed.",
                        )
                except TimeoutError:
                    pass
            raise
        except JobError as error:
            await self.report(user, status, str(error))
        except TelegramError as error:
            if error.too_large:
                message = "Telegram rejected the file size. Choose a lower quality or audio-only."
            elif error.code == 0 and action != "check":
                message = "Telegram did not confirm the upload. Check your chat before retrying."
            elif error.code == 429:
                message = f"Telegram asked the bot to wait. Try again in {max(1, error.retry_after)} seconds."
            else:
                message = "Telegram could not complete this request. Try again later."
            await self.report(user, status, message)
        except Exception:  # noqa: BLE001 - Keep API URLs and user data out of logs.
            LOG.error("Media job failed unexpectedly")
            await self.report(
                user,
                status,
                "The media job failed. Try again or contact the bot owner.",
            )
        finally:
            self.tasks.pop(user, None)

    async def report(self, user, status, message):
        if status and await self.safe(self.api.edit(user, status, message)):
            return
        await self.safe(self.api.send(user, message))

    async def show_options(self, user, menu, status, result):
        options = result["options"]
        oversized = result["oversized"]
        if not options:
            message = (
                "Every detected format exceeds Telegram’s limit."
                if oversized
                else "No downloadable formats were found for this video."
            )
            self.menus.pop(user, None)
            await self.report(user, status, message)
            return
        rows = [[button(menu, choice, option_label(choice))] for choice in options]
        rows.append([button(menu, "cancel", "Cancel")])
        message = "Choose a format."
        if oversized:
            message += (
                " Too large for Telegram: "
                + ", ".join(map(option_label, oversized))
                + "."
            )
        reply = await self.api.send(user, message, rows)
        menu.actions = {*options, "cancel"}
        menu.message_id = reply["message_id"]
        menu.expires = time.monotonic() + MENU_TTL
        await self.safe(self.api.edit(user, status, "Formats checked."))

    async def deliver(self, user, menu, choice, status, cwd):
        progress = "Downloading…"

        def on_event(event):
            nonlocal progress
            if "phase" in event:
                progress = event["phase"]
            elif event["progress"] is None:
                progress = f"Downloading… {event['bytes'] / 1_000_000:.1f} MB received."
            else:
                progress = f"Downloading… {event['progress']}% of the current stream."

        async def publish_progress():
            previous = ""
            while True:
                await asyncio.sleep(PROGRESS_INTERVAL)
                if progress != previous:
                    previous = progress
                    await self.safe(self.api.edit(user, status, progress))

        publisher = asyncio.create_task(publish_progress())
        try:
            result = await run_worker(
                "download", menu.url, cwd, self.runtime, choice, on_event
            )
        finally:
            publisher.cancel()
            await asyncio.gather(publisher, return_exceptions=True)
        name = result["file"]
        if not re.fullmatch(r"media\.[a-zA-Z0-9]{1,12}", name):
            raise JobError("The output file was invalid.")
        path = cwd / name
        if (
            path.is_symlink()
            or not path.is_file()
            or not 0 < path.stat().st_size <= UPLOAD_LIMIT
        ):
            raise JobError(
                "This file exceeds Telegram’s limit or is empty. Choose another format."
            )
        await self.safe(self.api.edit(user, status, "Uploading to Telegram…"))
        await self.api.upload(
            user, path, "document" if result.get("container") == "document" else choice
        )
        self.menus.pop(user, None)
        await self.safe(self.api.edit(user, status, "Done."))

    async def stop(self):
        self.stopping = True
        pending = list(self.tasks.values())
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
