"""Isolated yt-dlp job. Stdout carries bounded JSON events only."""

import ipaddress
import json
import os
import resource
import shutil
import socket
import sys
import time
from pathlib import Path

from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError

from media import (
    FILE_LIMIT,
    PLATFORMS,
    UPLOAD_LIMIT,
    choices,
    normalize_url,
    reject_media,
)


def emit(**event):
    print(json.dumps(event), flush=True)


class MediaError(Exception):
    pass


class QuietLogger:
    def __init__(self):
        self.last_error = ""

    def debug(self, _message):
        pass

    def warning(self, _message):
        pass

    def error(self, message):
        self.last_error = message.lower()


def guard_media_dns(resolve):
    # Restrict DNS results used by the Python media worker, including HTTP redirects.
    # The resolver still runs normally and can access the system's configured DNS server.
    def lookup(*args, **kwargs):
        addresses = []
        for record in resolve(*args, **kwargs):
            ip = ipaddress.ip_address(record[4][0].split("%", 1)[0])
            if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
                ip = ip.ipv4_mapped
            if ip.is_global and not ip.is_multicast:
                addresses.append(record)
        if not addresses:
            raise socket.gaierror(socket.EAI_NONAME, "Media address is not public")
        return addresses

    return lookup


def configure(runtime="deno"):
    runtime_path = shutil.which(runtime)
    return {
        "js_runtimes": {runtime: {"path": runtime_path}} if runtime_path else {},
        "remote_components": set(),
        "quiet": True,
        "noplaylist": True,
        "cachedir": False,
        "noprogress": True,
        "enable_file_urls": False,
        "nocolor": True,
        "socket_timeout": 12,
        "retries": 2,
        "extractor_retries": 1,
        "fragment_retries": 2,
        "skip_unavailable_fragments": False,
        "concurrent_fragment_downloads": 1,
        "ratelimit": 4 * 1024 * 1024,
        "max_filesize": FILE_LIMIT,
        "outtmpl": "media.%(ext)s",
        "match_filter": lambda info, *, incomplete: (
            None if incomplete else reject_media(info)
        ),
        "hls_prefer_native": True,
        "postprocessor_args": {
            "ffmpeg_i": ["-threads", "1"],
            "ffmpeg_o": ["-threads", "1"],
        },
        "nopart": False,
    }


def download(ydl, url, requested):
    # Extract and validate once per download, then use those exact responses for delivery.
    info = ydl.extract_info(url, download=False)
    if not info:
        raise MediaError("The platform did not return an accessible video.")
    if reason := reject_media(info):
        raise MediaError(reason)
    options, oversized = choices(info)
    if requested in oversized:
        raise MediaError(
            "This file exceeds Telegram’s limit. Try a lower quality or audio-only."
        )
    if requested not in options:
        raise MediaError("This format is no longer available. Send the link again.")
    plan = options[requested]
    config = dict(ydl.params)
    config["format"] = "+".join(plan["ids"])
    if len(plan["ids"]) == 2:
        config["merge_output_format"] = plan["container"]
    if plan["container"] == "mp3":
        config["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "96",
            }
        ]
    # Clear the default selection before applying the requested format to the same metadata.
    info.pop("requested_formats", None)
    info.pop("requested_downloads", None)
    with YoutubeDL(config) as downloader:
        result = downloader.process_ie_result(info, download=True)
    if not result:
        raise MediaError("The selected format could not be downloaded.")
    return plan["container"]


def main():
    op, raw_url, *args = sys.argv[1:]
    platform, url = normalize_url(raw_url)
    socket.getaddrinfo = guard_media_dns(socket.getaddrinfo)
    logger = QuietLogger()
    _, hard_limit = resource.getrlimit(resource.RLIMIT_FSIZE)
    limit = (
        FILE_LIMIT
        if hard_limit == resource.RLIM_INFINITY
        else min(FILE_LIMIT, hard_limit)
    )
    resource.setrlimit(resource.RLIMIT_FSIZE, (limit, hard_limit))
    config = configure(os.environ.get("CLIPFETCH_JS_RUNTIME", "deno"))
    paths = []
    last_progress = 0.0

    def report_progress(data):
        nonlocal last_progress
        if (
            data.get("status") != "downloading"
            or time.monotonic() - last_progress < 0.8
        ):
            return
        last_progress = time.monotonic()
        done = data.get("downloaded_bytes") or 0
        total = data.get("total_bytes") or data.get("total_bytes_estimate") or 0
        emit(
            progress=round(min(100, 100 * done / total)) if total else None, bytes=done
        )

    def report_processing(data):
        if data.get("status") == "started":
            emit(phase="Preparing file…")

    config.update(
        {
            "logger": logger,
            "allowed_extractors": PLATFORMS[platform][1],
            "progress_hooks": [report_progress],
            "postprocessor_hooks": [report_processing],
            "post_hooks": [paths.append],
        }
    )
    try:
        with YoutubeDL(config) as ydl:
            if op == "inspect":
                info = ydl.extract_info(url, download=False)
                if not info:
                    raise MediaError("The platform did not return an accessible video.")
                if reason := reject_media(info):
                    raise MediaError(reason)
                options, oversized = choices(info)
                emit(options=list(options), oversized=oversized)
                return 0
            if op != "download" or len(args) != 1:
                raise RuntimeError("Invalid worker invocation")
            container = download(ydl, url, args[0])
        if len(paths) != 1:
            raise MediaError(
                "The file was unavailable or exceeded Telegram’s limit. Try a smaller format."
            )
        output = Path(paths[0])
        if not output.is_file() or not 0 < output.stat().st_size <= UPLOAD_LIMIT:
            raise MediaError(
                "This file exceeds Telegram’s limit or is empty. Try a smaller format."
            )
        emit(file=output.name, container=container)
        return 0
    except MediaError as error:
        emit(error=str(error))
    except (DownloadError, OSError):
        message = logger.last_error
        if any(
            hint in message
            for hint in ("too large", "file size limit", "no space left", "filesize")
        ):
            emit(
                error="This file is too large to process or send. Try a lower quality or audio-only."
            )
        elif any(
            hint in message
            for hint in (
                "login",
                "log in",
                "sign in",
                "private",
                "403",
                "429",
                "captcha",
            )
        ):
            emit(
                error="The platform restricted access from this server. Try another publicly accessible video later."
            )
        else:
            emit(
                error="The platform could not deliver this video. Try another public link or retry later."
            )
    return 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:  # noqa: BLE001 - Raw errors can contain signed URLs or response data.
        emit(error="The media worker failed. Try again or contact the bot owner.")
        raise SystemExit(1)
