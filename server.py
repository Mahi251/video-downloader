"""A one-worker queue and static frontend for ClipFetch."""

import asyncio
import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import signal
import sys
import tempfile
import time
from collections import deque
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import web

from media import FILE_LIMIT, normalize_url

ROOT = Path(__file__).resolve().parent
LOG = logging.getLogger("clipfetch")
QUEUE_LIMIT = 5
JOB_LIMIT = 24
PER_USER_RATE = 4
GLOBAL_RATE = 16
RATE_WINDOW = 60
FILE_TTL = 600
RETAINED_BYTES = 300_000_000
WORKER_TIMEOUT = 150
SECURE_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}
FILENAME = re.compile(r"video\.(mp4|webm|mov|mkv)")


@dataclass
class Job:
    key: str
    platform: str
    url: str
    folder: Path
    client: str
    state: str = "queued"
    progress: int | None = None
    message: str = ""
    file: Path | None = None
    size: int = 0
    finished: float = 0
    stage: str = "queued"
    reason: str = ""


class JobFailure(Exception):
    def __init__(self, message, reason="worker_error"):
        super().__init__(message)
        self.reason = (
            reason
            if isinstance(reason, str) and re.fullmatch(r"[a-z_]{1,40}", reason)
            else "worker_error"
        )


async def run_worker(job, report):
    # Render may still have bot credentials in its dashboard. The media subprocess gets none.
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(job.folder),
        "TMPDIR": str(job.folder),
        "DENO_DIR": str(job.folder / "deno"),
        "DENO_NO_UPDATE_CHECK": "1",
        "DENO_V8_FLAGS": "--max-old-space-size=96",
        "MALLOC_ARENA_MAX": "2",
    }
    spawn = asyncio.create_task(
        asyncio.create_subprocess_exec(
            sys.executable,
            str(ROOT / "worker.py"),
            job.url,
            env=env,
            cwd=job.folder,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
            limit=16384,
        )
    )
    process = None
    try:
        process = await asyncio.shield(spawn)
        result = {}
        async with asyncio.timeout(WORKER_TIMEOUT):
            async for line in process.stdout:
                event = json.loads(line)
                if "stage" in event or "progress" in event:
                    report(event)
                else:
                    result = event
            code = await process.wait()
        if code or "error" in result:
            reason = result.get("reason", "worker_error")
            LOG.info(
                "media_job_failed platform=%s reason=%s",
                job.platform,
                reason
                if isinstance(reason, str) and re.fullmatch(r"[a-z_]{1,40}", reason)
                else "worker_error",
            )
            raise JobFailure(
                result.get("error") or "I couldn’t prepare the video. Try again.",
                reason,
            )
        return result.get("file")
    except TimeoutError:
        LOG.info("media_job_failed platform=%s reason=timeout", job.platform)
        raise JobFailure(
            "This video took too long. Try a shorter one.", "worker_timeout"
        ) from None
    finally:
        if process is None:
            process = await asyncio.shield(spawn)
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await process.communicate()


class Downloads:
    def __init__(self, root, run):
        self.root = root
        self.run = run
        self.jobs = {}
        self.queue = asyncio.Queue(maxsize=QUEUE_LIMIT)
        self.accepts = deque()

    def remove(self, job):
        self.jobs.pop(job.key, None)
        shutil.rmtree(job.folder, ignore_errors=True)

    def expire(self):
        now = time.monotonic()
        for job in tuple(self.jobs.values()):
            if job.finished and now - job.finished >= FILE_TTL:
                self.remove(job)

    def submit(self, platform, url, client):
        self.expire()
        now = time.monotonic()
        while self.accepts and now - self.accepts[0][0] >= RATE_WINDOW:
            self.accepts.popleft()
        if (
            len(self.accepts) >= GLOBAL_RATE
            or sum(key == client for _, key in self.accepts) >= PER_USER_RATE
        ):
            raise web.HTTPTooManyRequests(
                text=json.dumps(
                    {"error": "Too many requests. Please try again in a minute."}
                ),
                content_type="application/json",
                headers={"Retry-After": str(RATE_WINDOW)},
            )
        if any(
            job.client == client
            and job.url == url
            and job.state in {"queued", "working"}
            for job in self.jobs.values()
        ):
            raise web.HTTPConflict(
                text=json.dumps({"error": "This link is already being prepared."}),
                content_type="application/json",
            )
        if self.queue.full() or len(self.jobs) >= JOB_LIMIT:
            raise web.HTTPServiceUnavailable(
                text=json.dumps(
                    {"error": "The download queue is full. Try again in a moment."}
                ),
                content_type="application/json",
            )
        key = secrets.token_urlsafe(24)
        folder = self.root / key
        folder.mkdir(mode=0o700)
        job = Job(key, platform, url, folder, client)
        self.jobs[key] = job
        self.accepts.append((now, client))
        self.queue.put_nowait(job)
        return job

    def release_space(self):
        retained = sorted(
            (job for job in self.jobs.values() if job.state == "ready"),
            key=lambda job: job.finished,
        )
        size = sum(job.size for job in retained)
        for job in retained:
            if size + FILE_LIMIT <= RETAINED_BYTES:
                break
            self.remove(job)
            size -= job.size

    async def consume(self):
        while True:
            job = await self.queue.get()
            try:
                self.release_space()
                if shutil.disk_usage(self.root).free < FILE_LIMIT * 3:
                    raise JobFailure(
                        "There isn’t enough room to prepare this video right now. Try again in a moment."
                    )
                job.state = "working"
                job.stage = "extracting"
                job.message = "Opening the video link…"
                LOG.info("media_job_started platform=%s", job.platform)
                name = await self.run(job, partial(self.report, job))
                if not isinstance(name, str) or not FILENAME.fullmatch(name):
                    raise JobFailure("The video file wasn’t ready. Try the link again.")
                path = job.folder / name
                if (
                    path.is_symlink()
                    or not path.is_file()
                    or not 0 < path.stat().st_size <= FILE_LIMIT
                ):
                    raise JobFailure(
                        "The video file wasn’t the right size. Try a shorter video."
                    )
                job.size = path.stat().st_size
                job.state = "ready"
                job.file = path
                job.progress = 100
                job.message = "Your video is ready."
            except JobFailure as error:
                job.state = "failed"
                job.reason = error.reason
                job.message = str(error)
            except Exception as error:  # noqa: BLE001 - never log media URLs or error bodies
                job.state = "failed"
                job.message = "Something went wrong. Try the link again in a moment."
                LOG.error("media_job_exception type=%s", type(error).__name__)
            finally:
                job.finished = time.monotonic()
                for entry in job.folder.iterdir():
                    if entry != job.file:
                        if entry.is_dir() and not entry.is_symlink():
                            shutil.rmtree(entry, ignore_errors=True)
                        else:
                            entry.unlink(missing_ok=True)
                self.queue.task_done()

    def report(self, job, event):
        stage = event.get("stage")
        if isinstance(stage, str) and re.fullmatch(r"[a-z_]{1,32}", stage):
            job.stage = stage
            fields = {
                key: event[key]
                for key in (
                    "bytes",
                    "choices",
                    "attempt",
                    "estimate_bytes",
                    "elapsed_ms",
                )
                if type(event.get(key)) is int
            }
            reason = event.get("reason")
            if isinstance(reason, str) and re.fullmatch(r"[a-z_]{1,40}", reason):
                fields["reason"] = reason
            LOG.info("media_stage platform=%s stage=%s %s", job.platform, stage, fields)
        if stage == "preparing":
            job.message = "Preparing your file…"
        elif stage == "download_started" or "progress" in event:
            job.message = "Downloading the video…"
            progress = event.get("progress")
            job.progress = min(98, max(0, progress)) if type(progress) is int else None

    async def sweep(self):
        while True:
            await asyncio.sleep(30)
            self.expire()


def client_key(request, trust_proxy):
    remote = request.remote or ""
    if trust_proxy:
        # Use the address appended by the reverse proxy, ignoring any client-supplied prefix.
        remote = (
            request.headers.get("X-Forwarded-For", remote).rsplit(",", 1)[-1].strip()
        )
    try:
        return str(ipaddress.ip_address(remote))
    except ValueError:
        return "unknown"


def create_app(*, run=run_worker, trust_proxy=False, origin="", revision=""):
    app = web.Application(client_max_size=4096)
    manager = None

    async def lifecycle(_app):
        nonlocal manager
        with tempfile.TemporaryDirectory(prefix="clipfetch-web-") as root:
            manager = Downloads(Path(root), run)
            tasks = [
                asyncio.create_task(manager.consume()),
                asyncio.create_task(manager.sweep()),
            ]
            try:
                yield
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    async def home(_request):
        return web.FileResponse(ROOT / "static" / "index.html", headers=SECURE_HEADERS)

    async def health(_request):
        headers = (
            {"X-ClipFetch-Revision": revision[:12]}
            if re.fullmatch(r"[0-9a-f]{40}", revision)
            else {}
        )
        return web.Response(text="ok\n", headers={**SECURE_HEADERS, **headers})

    async def create(request):
        supplied = request.headers.get("Origin")
        target = origin or f"{request.scheme}://{request.host}"
        if request.headers.get("Sec-Fetch-Site") == "cross-site" or (
            supplied and supplied != target
        ):
            return web.json_response(
                {"error": "Please open ClipFetch directly to download."}, status=403
            )
        if request.content_type != "application/json":
            return web.json_response(
                {"error": "Please enter a video link."}, status=415
            )
        try:
            data = await request.json()
            if not isinstance(data, dict) or not isinstance(data.get("url"), str):
                raise TypeError
            platform, url = normalize_url(data["url"].strip())
        except (TypeError, ValueError):
            return web.json_response(
                {"error": "Paste a YouTube video, Instagram Reel, or TikTok link."},
                status=400,
            )
        job = manager.submit(platform, url, client_key(request, trust_proxy))
        return web.json_response({"id": job.key}, status=202, headers=SECURE_HEADERS)

    async def status(request):
        manager.expire()
        job = manager.jobs.get(request.match_info["key"])
        if not job:
            return web.json_response(
                {"error": "This download has expired. Send the link again."}, status=404
            )
        message = job.message or "Waiting in line…"
        result = {"state": job.state, "progress": job.progress, "message": message}
        if job.state == "failed":
            result.update(stage=job.stage, reason=job.reason or "internal_error")
        if job.state == "ready":
            result["download"] = f"/api/jobs/{job.key}/file"
        return web.json_response(result, headers=SECURE_HEADERS)

    async def file(request):
        manager.expire()
        job = manager.jobs.get(request.match_info["key"])
        if not job or job.state != "ready" or not job.file:
            raise web.HTTPNotFound(
                text="This download has expired. Send the link again."
            )
        return web.FileResponse(
            job.file,
            headers={
                **SECURE_HEADERS,
                "Content-Disposition": f'attachment; filename="clipfetch{job.file.suffix}"',
                "Content-Type": "application/octet-stream",
            },
        )

    app.cleanup_ctx.append(lifecycle)
    app.router.add_get("/", home)
    app.router.add_static("/static/", ROOT / "static")
    app.router.add_get("/healthz", health)
    app.router.add_post("/api/jobs", create)
    app.router.add_get(r"/api/jobs/{key:[A-Za-z0-9_-]{32}}", status)
    app.router.add_get(r"/api/jobs/{key:[A-Za-z0-9_-]{32}}/file", file)
    return app


if __name__ == "__main__":
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    public_origin = os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/")
    if public_origin:
        assert urlsplit(public_origin).scheme == "https"
    web.run_app(
        create_app(
            trust_proxy=os.environ.get("RENDER") == "true",
            origin=public_origin,
            revision=os.environ.get("RENDER_GIT_COMMIT", ""),
        ),
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "10000")),
        access_log=None,
        shutdown_timeout=8,
        print=None,
    )
