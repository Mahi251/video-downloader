"""Private Telegram long-polling bot."""

import asyncio
import json
import logging
import os
import re
import signal
import sys
import tempfile
from collections import deque
from dataclasses import dataclass
from pathlib import Path

import aiohttp

from media import UPLOAD_LIMIT, normalize_url

ROOT = Path(__file__).resolve().parent
LOG = logging.getLogger("clipfetch")
QUEUE_LIMIT = 8
DEFAULT_QUALITY = "720"
PROGRESS_INTERVAL = 3


class TelegramError(Exception):
    def __init__(self, code, retry_after=0, too_large=False, reason="api_error"):
        super().__init__(f"Telegram error {code}")
        self.code = code
        self.retry_after = retry_after
        self.too_large = too_large
        self.reason = reason


class JobError(Exception):
    def __init__(self, message, *, retryable=False):
        super().__init__(message)
        self.retryable = retryable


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
        except aiohttp.ClientConnectorError:
            raise TelegramError(0, reason="connection_not_opened") from None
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
            if method == "sendVideo":
                form.add_field("supports_streaming", "true")
            form.add_field(field_name, media, filename=path.name)
            await self.request(method, None, form=form, timeout=160)


@dataclass(frozen=True)
class Request:
    user: int
    url: str
    choice: str


def private_sender(message, sender):
    if not isinstance(message, dict) or not isinstance(sender, dict):
        return None
    chat = message.get("chat", {})
    if not isinstance(chat, dict):
        return None
    if (
        chat.get("type") == "private"
        and type(chat.get("id")) is int
        and chat["id"] > 0
        and chat["id"] == sender.get("id")
        and not sender.get("is_bot")
    ):
        return chat.get("id")
    return None


def video_link(text):
    # Telegram shares often include a title or caption before the link.
    for match in re.finditer(r"https://[^\s<>]+", text, re.IGNORECASE):
        try:
            return normalize_url(match[0].rstrip(".,!?;)]}"))[1]
        except ValueError:
            continue
    return None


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
        async with asyncio.timeout(240):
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
                result.get(
                    "error", "Something went wrong. Try sending the link again."
                ),
                retryable=result.get("retryable") is True,
            )
        return result
    except TimeoutError:
        raise JobError("This video took too long. Try a shorter one.") from None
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
        self.pending = deque()
        self.active = None
        self.runner = None
        self.stopping = False

    def authorized_private_sender(self, message, sender):
        user = private_sender(message, sender)
        if user is None:
            LOG.info(
                "telegram_authorization result=denied reason=non_private_or_invalid_sender"
            )
        elif self.allowed is not None and user not in self.allowed:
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
            await self.old_button(update["callback_query"])
            return
        if "message" not in update:
            return
        message = update["message"]
        user = self.authorized_private_sender(message, message.get("from", {}))
        if user is None:
            return
        text = message.get("text") or message.get("caption")
        if not isinstance(text, str):
            LOG.info("telegram_update_ignored reason=non_text_message")
            await self.api.send(user, "Please send me a video link.")
            return
        command = re.match(
            r"^/(start|help|id|quality|360|720|1080|audio)(?:@[A-Za-z0-9_]+)?(?:\s+|$)",
            text.strip(),
            re.IGNORECASE,
        )
        action = command[1].lower() if command else None
        if action == "id":
            await self.api.send(user, f"Your Telegram user ID is {user}.")
        elif action in {"start", "help"}:
            await self.api.send(
                user,
                "Hi! Send me a YouTube, Instagram Reel, or TikTok link. "
                "Only send videos you own or have permission to download.",
            )
        elif action == "quality":
            await self.api.send(
                user,
                "Send a link for a regular video. For a different size, type "
                "/360 or /1080 before the link. For sound only, type /audio before the link.",
            )
        else:
            url = video_link(text)
            if not url:
                await self.api.send(
                    user, "Please send a YouTube, Instagram Reel, or TikTok link."
                )
                return
            choice = (
                action if action in {"360", "720", "1080", "audio"} else DEFAULT_QUALITY
            )
            await self.enqueue(Request(user, url, choice))

    async def old_button(self, query):
        user = self.authorized_private_sender(
            query.get("message"), query.get("from", {})
        )
        if user is None or not isinstance(query.get("id"), str):
            return
        notice = "Just send me the link again."
        try:
            await self.api.answer(query["id"], notice)
        except TelegramError as error:
            if error.code != 400:
                raise
            await self.api.send(user, notice)

    async def enqueue(self, request):
        user = request.user
        if (self.active and self.active.user == user) or any(
            item.user == user for item in self.pending
        ):
            await self.api.send(
                user, "I already have a video for you. Please wait for it."
            )
            return
        if len(self.pending) >= QUEUE_LIMIT:
            await self.api.send(
                user,
                "There’s a line right now. Please send the link again in a few minutes.",
            )
            return
        self.pending.append(request)
        if self.runner is None:
            self.runner = asyncio.create_task(self.run_queue())
        else:
            await self.safe(
                self.api.send(
                    user, "You’re in line. I’ll send your video when it’s ready."
                )
            )

    async def run_queue(self):
        try:
            while self.pending and not self.stopping:
                self.active = self.pending.popleft()
                await self.job(self.active)
        finally:
            self.active = None
            self.runner = None

    async def safe(self, call):
        try:
            return await call
        except TelegramError:
            return None

    async def report(self, user, status, message):
        if status and await self.safe(self.api.edit(user, status, message)):
            return
        await self.safe(self.api.send(user, message))

    async def job(self, request):
        user = request.user
        status = None
        try:
            reply = await self.safe(
                self.api.send(
                    user,
                    "Getting your video…"
                    if request.choice != "audio"
                    else "Getting the audio…",
                )
            )
            status = reply["message_id"] if reply else None
            await self.deliver(request, status)
        except asyncio.CancelledError:
            try:
                async with asyncio.timeout(2):
                    await self.report(
                        user,
                        status,
                        "I had to stop. If the file didn’t arrive, send the link again.",
                    )
            except TimeoutError:
                pass
            raise
        except JobError as error:
            await self.report(user, status, str(error))
        except TelegramError as error:
            if error.too_large:
                message = "This video is too big to send. Try a shorter video."
            elif error.code == 0 and error.reason != "connection_not_opened":
                message = (
                    "Check if your video arrived. If it didn’t, send the link again."
                )
            else:
                message = "I couldn’t send it. Please send the link again in a moment."
            await self.report(user, status, message)
        except Exception:  # noqa: BLE001 - Keep API URLs and user data out of logs.
            LOG.error("Media job failed unexpectedly")
            await self.report(
                user, status, "Something went wrong. Please send the link again."
            )

    async def upload_with_retry(self, user, path, choice):
        try:
            await self.api.upload(user, path, choice)
        except TelegramError as error:
            if error.code == 429 and error.retry_after <= 20:
                await asyncio.sleep(max(error.retry_after, 1))
            elif error.reason == "connection_not_opened":
                await asyncio.sleep(1)
            else:
                # If a request timed out during upload, a retry could send a second copy.
                raise
            await self.api.upload(user, path, choice)

    async def deliver(self, request, status):
        user, choice = request.user, request.choice
        retried = lowered = False
        while True:
            with tempfile.TemporaryDirectory(
                prefix="job-", dir=self.temp_root
            ) as temporary:
                cwd = Path(temporary)
                try:
                    result = await self.download(request, choice, cwd, status)
                except JobError as error:
                    if not error.retryable or retried:
                        raise
                    retried = True
                    if status:
                        await self.safe(self.api.edit(user, status, "Trying again…"))
                    await asyncio.sleep(2)
                    continue
                name = result.get("file")
                allowed_names = (
                    {"media.mp3", "media.m4a"} if choice == "audio" else {"media.mp4"}
                )
                if name not in allowed_names:
                    raise JobError(
                        "I couldn’t get that file. Please send the link again."
                    )
                path = cwd / name
                if path.is_symlink() or not path.is_file() or path.stat().st_size == 0:
                    raise JobError(
                        "I couldn’t get that file. Please send the link again."
                    )
                try:
                    if path.stat().st_size > UPLOAD_LIMIT:
                        raise TelegramError(413, too_large=True)
                    if status:
                        await self.safe(self.api.edit(user, status, "Sending it now…"))
                    await self.upload_with_retry(user, path, choice)
                except TelegramError as error:
                    height = result.get("height", 0)
                    if (
                        not error.too_large
                        or choice == "audio"
                        or lowered
                        or height <= 144
                    ):
                        raise
                    lowered = True
                    choice = str(min(height - 1, 480 if height > 480 else 360))
                    if status:
                        await self.safe(
                            self.api.edit(user, status, "Trying a smaller video…")
                        )
                    continue
            if status:
                await self.safe(self.api.edit(user, status, "Here you go!"))
            return

    async def download(self, request, choice, cwd, status):
        progress = "Getting your video…" if choice != "audio" else "Getting the audio…"

        def on_event(event):
            nonlocal progress
            if "phase" in event:
                progress = "Getting it ready…"
            elif event["progress"] is not None:
                progress = f"Downloading… {event['progress']}%"

        async def publish_progress():
            previous = progress
            while True:
                await asyncio.sleep(PROGRESS_INTERVAL)
                if progress != previous:
                    previous = progress
                    await self.safe(self.api.edit(request.user, status, progress))

        publisher = asyncio.create_task(publish_progress()) if status else None
        try:
            return await run_worker(
                "download", request.url, cwd, self.runtime, choice, on_event
            )
        finally:
            if publisher:
                publisher.cancel()
                await asyncio.gather(publisher, return_exceptions=True)

    async def stop(self):
        self.stopping = True
        waiting = tuple(self.pending)
        self.pending.clear()
        active = self.runner
        if active:
            active.cancel()
            await asyncio.gather(active, return_exceptions=True)
        if waiting:
            try:
                async with asyncio.timeout(2):
                    await asyncio.gather(
                        *(
                            self.safe(
                                self.api.send(
                                    item.user,
                                    "I had to stop. Please send your link again.",
                                )
                            )
                            for item in waiting
                        )
                    )
            except TimeoutError:
                pass
