"""Isolated yt-dlp job. Stdout carries bounded JSON events only."""

import ipaddress
import json
import os
import resource
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError

from media import (
    FILE_LIMIT,
    PLATFORMS,
    UPLOAD_LIMIT,
    audio_plan,
    normalize_url,
    number,
    reject_media,
    video_plans,
)


def emit(**event):
    print(json.dumps(event), flush=True)


class MediaError(Exception):
    def __init__(self, message, *, retryable=False):
        super().__init__(message)
        self.retryable = retryable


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


def available_info(ydl, url):
    info = ydl.extract_info(url, download=False)
    if not info:
        raise MediaError("I couldn’t open that video. Check the link and try again.")
    if reason := reject_media(info):
        raise MediaError(reason)
    return info


def download_audio(ydl, url):
    info = available_info(ydl, url)
    plan = audio_plan(info)
    if not plan:
        raise MediaError(
            "I couldn’t get the audio. Try a shorter video or a different link."
        )
    return download_plan(ydl, info, plan)


def download_plan(ydl, info, plan, *, overrides=None):
    config = {**ydl.params, **(overrides or {})}
    info = dict(info)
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


def too_large(message):
    return any(
        hint in message
        for hint in ("too large", "file size limit", "filesize", "errno 27")
    )


def convert_video(source, destination, ceiling, duration):
    # Re-encode only a bounded-length clip, with a bitrate well below the upload cap.
    if not duration:
        probe = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-protocol_whitelist",
                "file,pipe",
                "-show_entries",
                "format=duration",
                "-of",
                "json",
                str(source),
            ],
            capture_output=True,
            timeout=8,
            check=True,
        )
        duration = number(float(json.loads(probe.stdout)["format"]["duration"]))
    if not 0 < duration <= 300:
        raise MediaError("This video is too big to send. Try a shorter video.")
    bitrate = min(2_500_000, int(UPLOAD_LIMIT * 0.90 * 8 / duration) - 96_000)
    # Scale the shorter side, preserving orientation and even dimensions for Telegram.
    scale = (
        f"scale=w='if(gte(iw,ih),-2,trunc(min(iw,{ceiling})/2)*2)'"
        f":h='if(gte(iw,ih),trunc(min(ih,{ceiling})/2)*2,-2)'"
    )
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-threads",
            "1",
            "-filter_threads",
            "1",
            "-protocol_whitelist",
            "file,pipe",
            "-i",
            str(source),
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
            "-vf",
            scale,
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-threads",
            "1",
            "-b:v",
            str(bitrate),
            "-maxrate",
            str(bitrate),
            "-bufsize",
            str(bitrate),
            "-c:a",
            "aac",
            "-b:a",
            "96k",
            "-max_muxing_queue_size",
            "128",
            "-map_metadata",
            "-1",
            "-movflags",
            "+faststart",
            str(destination),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=90,
        check=True,
    )


def download_video(ydl, url, ceiling, destination):
    info = available_info(ydl, url)
    for plan in video_plans(info, ceiling):
        with tempfile.TemporaryDirectory(dir=destination.parent) as folder:
            paths = []
            options = {
                "outtmpl": str(Path(folder) / "source.%(ext)s"),
                "post_hooks": [paths.append],
            }
            try:
                download_plan(ydl, info, plan, overrides=options)
            except (DownloadError, OSError):
                if too_large(ydl.params["logger"].last_error):
                    continue
                raise
            if len(paths) != 1:
                # yt-dlp can skip an oversized file without returning a download error.
                continue
            output = Path(paths[0])
            if not output.is_file():
                continue
            if plan.get("convert"):
                converted = Path(folder) / "converted.mp4"
                try:
                    convert_video(
                        output, converted, plan["height"], number(info.get("duration"))
                    )
                except (subprocess.SubprocessError, ValueError, KeyError):
                    raise MediaError(
                        "I couldn’t make this video small enough. Try a shorter video."
                    ) from None
                output = converted
            if 0 < output.stat().st_size <= UPLOAD_LIMIT:
                output.replace(destination)
                return plan["height"]
    raise MediaError(
        "I couldn’t get a small enough video. Try a shorter video or a different link."
    )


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
            if op != "download" or len(args) != 1:
                raise RuntimeError("Invalid worker invocation")
            if args[0] != "audio":
                if not args[0].isdecimal() or not 1 <= int(args[0]) <= 1080:
                    raise RuntimeError("Invalid requested quality")
                height = download_video(
                    ydl, url, int(args[0]), Path.cwd() / "media.mp4"
                )
                emit(file="media.mp4", height=height)
                return 0
            container = download_audio(ydl, url)
        if len(paths) != 1:
            raise MediaError("I couldn’t get that file. Try a shorter video.")
        output = Path(paths[0])
        if not output.is_file() or not 0 < output.stat().st_size <= UPLOAD_LIMIT:
            raise MediaError("This file is too big to send. Try a shorter video.")
        emit(file=output.name, container=container)
        return 0
    except MediaError as error:
        emit(error=str(error), retryable=error.retryable)
    except (DownloadError, OSError) as error:
        message = logger.last_error
        if too_large(message):
            emit(error="This video is too big to send. Try a shorter video.")
        elif any(
            hint in message
            for hint in ("login", "log in", "sign in", "private", "403", "captcha")
        ):
            emit(
                error="I couldn’t open that video. Try a public link you have permission to use."
            )
        else:
            transient = isinstance(error, (TimeoutError, ConnectionError)) or any(
                hint in message
                for hint in (
                    "timed out",
                    "timeout",
                    "connection",
                    "429",
                    "temporarily",
                    "http error 50",
                    "incomplete read",
                )
            )
            emit(
                error="I couldn’t get that video. Check the link and send it again.",
                retryable=transient,
            )
    return 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:  # noqa: BLE001 - Raw errors can contain signed URLs or response data.
        emit(error="Something went wrong. Try sending the link again.")
        raise SystemExit(1)
