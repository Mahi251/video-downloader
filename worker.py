"""Extract and fetch a single platform video in a bounded subprocess."""

import ipaddress
import json
import resource
import socket
import sys
import tempfile
import time
from pathlib import Path

from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError

from media import (
    DURATION_LIMIT,
    FILE_LIMIT,
    PLATFORMS,
    allowed_host,
    allowed_media_url,
    download_plans,
    normalize_url,
    number,
    reject_media,
)


def emit(**event):
    print(json.dumps(event), flush=True)


class MediaError(Exception):
    def __init__(self, message, code):
        super().__init__(message)
        self.code = code


class QuietLogger:
    def __init__(self):
        self.error_code = "unknown"

    def debug(self, _message):
        pass

    def warning(self, message):
        # Warnings may contain URLs. Classify them without printing their bodies.
        code = classify(message)
        if code != "unknown":
            self.error_code = code

    error = warning


def classify(raw):
    raw = str(raw).lower()
    for markers, code in (
        (
            ("blocked media domain", "blocked non-public media address"),
            "delivery_host_rejected",
        ),
        (
            ("unable to extract webpage video data", "unable to find video data"),
            "platform_response_unrecognized",
        ),
        (
            ("file too large", "exceeds the size limit", "larger than max-filesize"),
            "too_large",
        ),
        (("no space left", "disk quota"), "no_disk_space"),
        (("429", "too many requests", "rate-limit"), "platform_rate_limit"),
        (
            (
                "confirm you’re not a bot",
                "confirm you're not a bot",
                "captcha",
                "sign in",
                "login",
                "log in",
                "private",
                "blocked from accessing",
            ),
            "platform_restricted",
        ),
        (("403", "forbidden"), "platform_forbidden"),
        (("404", "not found", "unavailable", "removed"), "not_found"),
        (("timed out", "timeout"), "network_timeout"),
        (
            ("connection", "temporary failure", "unable to download webpage"),
            "network_error",
        ),
    ):
        if any(marker in raw for marker in markers):
            return code
    return "unknown"


def guard_dns(platform, resolve):
    def lookup(host, port, *args, **kwargs):
        if (
            port not in {443, "443", "https"}
            or not isinstance(host, str)
            or not allowed_host(platform, host)
        ):
            raise socket.gaierror(socket.EAI_NONAME, "Blocked media domain")
        records = []
        for record in resolve(host, port, *args, **kwargs):
            ip = ipaddress.ip_address(record[4][0].split("%", 1)[0])
            if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
                ip = ip.ipv4_mapped
            if (
                ip.is_global
                and not ip.is_multicast
                and not getattr(ip, "is_site_local", False)
            ):
                records.append(record)
        if not records:
            raise socket.gaierror(socket.EAI_NONAME, "Blocked non-public media address")
        # Prefer IPv4 when both families are offered to avoid a slow IPv6 fallback.
        return sorted(records, key=lambda item: item[0] != socket.AF_INET)

    return lookup


class PlatformDL(YoutubeDL):
    def urlopen(self, request):
        url = (
            request
            if isinstance(request, str)
            else getattr(request, "url", getattr(request, "full_url", None))
        )
        if not allowed_media_url(self.params["platform"], url):
            raise DownloadError("Blocked media domain")
        return super().urlopen(request)


def options_for(platform, logger):
    return {
        "platform": platform,
        "allowed_extractors": PLATFORMS[platform][1],
        "quiet": True,
        "nocolor": True,
        "noprogress": True,
        "noplaylist": True,
        "cachedir": False,
        "enable_file_urls": False,
        "proxy": "",
        "socket_timeout": 8,
        "retries": 1,
        "extractor_retries": 0,
        "fragment_retries": 1,
        "skip_unavailable_fragments": False,
        "concurrent_fragment_downloads": 1,
        "ratelimit": 6 * 1024 * 1024,
        "max_filesize": FILE_LIMIT,
        "remote_components": set(),
        "js_runtimes": {"deno": {}},
        "logger": logger,
        "postprocessor_args": {
            # FFmpeg only handles files written by the guarded downloader.
            "ffmpeg_i": ["-protocol_whitelist", "file,pipe", "-threads", "1"],
            "ffmpeg_o": ["-threads", "1"],
        },
        "match_filter": lambda info, *, incomplete: (
            None if incomplete else reject_media(info)
        ),
    }


def failure_message(code):
    if code in {"platform_restricted", "platform_forbidden", "platform_rate_limit"}:
        return "This platform didn’t allow the download. Try another public video or try again later."
    if code == "too_large":
        return "This video is too large for the free service. Try a shorter video."
    if code in {"network_timeout", "network_error"}:
        return "The video site took too long to respond. Try again in a moment."
    if code == "delivery_host_rejected":
        return "This video uses a delivery address the service doesn’t accept. Try another public link."
    if code == "platform_response_unrecognized":
        return "The platform didn’t provide a video for this link. Try another public link."
    if code == "not_found":
        return "I couldn’t find that video. Check that the link still opens."
    return "I couldn’t download that video. Try another public link."


def fetch_video(platform, url, *, downloader=PlatformDL, plans_for=download_plans):
    logger = QuietLogger()
    options = options_for(platform, logger)
    started = time.monotonic()
    for attempt in (1, 2):
        logger.error_code = "unknown"
        try:
            with downloader(options) as runner:
                info = runner.extract_info(url, download=False)
        except DownloadError as error:
            code = (
                logger.error_code if logger.error_code != "unknown" else classify(error)
            )
            emit(
                stage="extraction_failed",
                reason=code,
                attempt=attempt,
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )
            if attempt == 1 and code in {"network_timeout", "network_error"}:
                continue
            raise MediaError(failure_message(code), code) from None
        else:
            break
    if not isinstance(info, dict):
        raise MediaError("I couldn’t open that public video.", "no_metadata")
    if reason := reject_media(info):
        raise MediaError(reason, "unsupported_video")
    if number(info.get("duration")) > DURATION_LIMIT:
        raise MediaError("This video is longer than the 20-minute limit.", "too_long")
    # Pin unique safe IDs so the second yt-dlp pass cannot reinterpret platform IDs.
    info = {
        **info,
        "formats": [
            {**fmt, "format_id": str(index)}
            for index, fmt in enumerate(info.get("formats") or [], 1)
            if isinstance(fmt, dict)
        ],
    }
    plans = plans_for(info, platform)
    emit(
        stage="extracted",
        choices=len(plans),
        elapsed_ms=int((time.monotonic() - started) * 1000),
    )
    if not plans:
        raise MediaError(
            "No downloadable version of this video was available. Try another public link.",
            "no_formats",
        )
    problem = "unknown"
    for index, (pair, container, estimate) in enumerate(plans, 1):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as folder:
            marks = {}
            last_update = 0.0
            paths = []

            def progress(data):
                nonlocal last_update
                if data.get("status") not in {"downloading", "finished"}:
                    return
                key = data.get("filename")
                marks[key] = (  # noqa: B023
                    data.get("downloaded_bytes") or data.get("total_bytes") or 0,
                    data.get("total_bytes") or data.get("total_bytes_estimate") or 0,
                )
                received = sum(item[0] for item in marks.values())  # noqa: B023
                if received > FILE_LIMIT:
                    raise MediaError(failure_message("too_large"), "too_large")
                if time.monotonic() - last_update >= 1:
                    last_update = time.monotonic()
                    total = estimate or (  # noqa: B023
                        sum(item[1] for item in marks.values())  # noqa: B023
                        if len(marks) == len(pair)  # noqa: B023
                        else 0
                    )
                    emit(
                        progress=min(98, int(received * 100 / total))
                        if total
                        else None,
                        bytes=received,
                    )

            def postprocess(data):
                if data.get("status") == "started":
                    emit(stage="preparing")

            # A callable selector carries validated format dictionaries directly, without parsing format IDs.
            def select(context, pair=pair, container=container):
                formats = {fmt["format_id"]: fmt for fmt in context["formats"]}
                streams = [
                    formats[fmt["format_id"]]
                    for fmt in pair
                    if fmt["format_id"] in formats
                ]
                if len(streams) == 1 and len(pair) == 1:
                    yield streams[0]
                elif len(streams) == len(pair):
                    yield {
                        "format_id": "+".join(fmt["format_id"] for fmt in streams),
                        "ext": container,
                        "requested_formats": streams,
                        "protocol": "+".join(fmt["protocol"] for fmt in streams),
                    }

            info.pop("requested_formats", None)
            info.pop("requested_downloads", None)
            emit(stage="download_started", attempt=index, estimate_bytes=estimate)
            logger.error_code = "unknown"
            try:
                with downloader(
                    {
                        **options,
                        "format": select,
                        "outtmpl": str(Path(folder) / "source.%(ext)s"),
                        "merge_output_format": container,
                        "progress_hooks": [progress],
                        "postprocessor_hooks": [postprocess],
                        "post_hooks": [paths.append],
                    }
                ) as runner:
                    runner.process_ie_result(dict(info), download=True)
            except (DownloadError, MediaError, OSError) as error:
                problem = (
                    error.code if isinstance(error, MediaError) else logger.error_code
                )
                if problem == "unknown":
                    problem = classify(error)
                emit(stage="download_failed", reason=problem, attempt=index)
                if problem in {
                    "platform_rate_limit",
                    "platform_restricted",
                    "network_timeout",
                    "no_disk_space",
                }:
                    break
                continue
            if len(paths) != 1:
                problem = "unavailable_format"
                emit(stage="download_failed", reason=problem, attempt=index)
                continue
            path = Path(paths[0])
            actual_bytes = path.stat().st_size
            if actual_bytes == 0 or actual_bytes > FILE_LIMIT:
                problem = "too_large" if actual_bytes else "empty_file"
                emit(stage="download_failed", reason=problem, bytes=actual_bytes)
                continue
            name = f"video.{container}"
            path.replace(name)
            emit(stage="download_complete", bytes=actual_bytes)
            return name
    raise MediaError(failure_message(problem), problem)


def main():
    platform, url = normalize_url(sys.argv[1])
    socket.getaddrinfo = guard_dns(platform, socket.getaddrinfo)
    _, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    cap = FILE_LIMIT + 1
    resource.setrlimit(
        resource.RLIMIT_FSIZE, (min(cap, hard) if hard >= 0 else cap, hard)
    )
    try:
        emit(file=fetch_video(platform, url))
    except MediaError as error:
        emit(error=str(error), reason=error.code)
        return 1
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:  # noqa: BLE001 - upstream error bodies can contain signed URLs.
        emit(
            error="Something went wrong preparing the video. Try again in a moment.",
            reason=classify(error),
        )
        raise SystemExit(1)
