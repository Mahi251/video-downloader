"""URL admission and format selection shared by the bot and worker."""

import re
from urllib.parse import parse_qs, urlsplit

UPLOAD_LIMIT = 47_000_000
FILE_LIMIT = 49_000_000
QUALITIES = (360, 720, 1080)
PLATFORMS = {
    "youtube": ("YouTube", ["youtube"]),
    "instagram": ("Instagram Reels", ["instagram"]),
    "tiktok": ("TikTok", ["tiktok", r"vm\.tiktok"]),
}
YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"}
INSTAGRAM_HOSTS = {"instagram.com", "www.instagram.com", "m.instagram.com"}
TIKTOK_HOSTS = {"tiktok.com", "www.tiktok.com", "m.tiktok.com"}
TIKTOK_SHORT_HOSTS = {"vm.tiktok.com", "vt.tiktok.com"}


def normalize_url(raw):
    if (
        not isinstance(raw, str)
        or len(raw) > 2048
        or re.search(r"[\s\\\x00-\x1f\x7f]", raw)
    ):
        raise ValueError("Send one complete HTTPS video link.")
    url = urlsplit(raw)
    host = url.hostname
    if url.scheme != "https" or not host or url.netloc.lower() != host:
        raise ValueError("Send a direct HTTPS link without credentials or a port.")
    path = url.path.rstrip("/")
    if host in YOUTUBE_HOSTS:
        if host == "youtu.be":
            video_id = path.removeprefix("/")
        elif path == "/watch":
            ids = parse_qs(url.query, keep_blank_values=True, max_num_fields=40).get(
                "v", []
            )
            video_id = ids[0] if len(ids) == 1 else ""
        else:
            match = re.fullmatch(r"/(?:shorts|live)/([\w-]+)", path, re.ASCII)
            video_id = match[1] if match else ""
        if re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
            return "youtube", f"https://www.youtube.com/watch?v={video_id}"
    if host in INSTAGRAM_HOSTS and re.fullmatch(r"/reels?/[A-Za-z0-9_-]{1,32}", path):
        return "instagram", f"https://www.instagram.com/reel/{path.split('/')[-1]}/"
    if host in TIKTOK_HOSTS and re.fullmatch(
        r"/@[A-Za-z0-9_.]{1,32}/video/[0-9]{1,25}", path
    ):
        return "tiktok", f"https://www.tiktok.com{path}"
    if host in TIKTOK_SHORT_HOSTS and re.fullmatch(r"/[A-Za-z0-9]{1,32}", path):
        return "tiktok", f"https://{host}{path}/"
    if host in TIKTOK_HOSTS and re.fullmatch(r"/t/[A-Za-z0-9]{1,32}", path):
        return "tiktok", f"https://www.tiktok.com{path}/"
    raise ValueError("Send a YouTube video, Instagram Reel, or TikTok video link.")


def reject_media(info):
    if info.get("_type") in {"playlist", "multi_video"}:
        return "Only single videos are supported."
    if info.get("live_status") in {"is_live", "is_upcoming", "post_live"} or info.get(
        "is_live"
    ):
        return "Try again after the live video is published as a recording."
    if info.get("has_drm") or info.get("availability") in {
        "private",
        "premium_only",
        "subscriber_only",
        "needs_auth",
    }:
        return "This video requires access that the bot cannot use."
    return None


def number(value):
    return value if type(value) in (int, float) and 0 < value < 10**15 else 0


def resolution(fmt):
    width, height = (number(fmt.get(key)) for key in ("width", "height"))
    return int(min(width, height) if width and height else height)


def file_size(formats):
    sizes = [number(fmt.get("filesize")) for fmt in formats]
    return sum(sizes) if all(sizes) else None


def aac(fmt):
    return (fmt.get("acodec") or "").startswith(("mp4a", "aac"))


def avc(fmt):
    return (fmt.get("vcodec") or "").startswith(("avc", "h264"))


def choices(info):
    formats = [
        fmt
        for fmt in info.get("formats", [])
        if re.fullmatch(r"[A-Za-z0-9_-]{1,80}", fmt.get("format_id") or "")
        and fmt.get("format_id")
        not in {"best", "worst", "all", "mergeall", "b", "w", "bv", "ba", "wv", "wa"}
        and not fmt.get("has_drm")
        and fmt.get("protocol") in {"https", "http_dash_segments", "m3u8_native"}
        and (fmt.get("url") or "").startswith("https://")
    ]
    audios = [
        fmt
        for fmt in formats
        if fmt.get("vcodec") == "none" and fmt.get("acodec") not in {None, "none"}
    ]
    videos = [fmt for fmt in formats if fmt.get("vcodec") != "none" and resolution(fmt)]
    result, oversized = {}, []
    for quality in (*QUALITIES, max((resolution(fmt) for fmt in videos), default=0)):
        if not quality or str(quality) in result or str(quality) in oversized:
            continue
        candidates = []
        for video in videos:
            if resolution(video) != quality:
                continue
            if video.get("acodec") == "none" and audios:
                streams = [(video, audio) for audio in audios]
            else:
                streams = [(video,)]
            for pair in streams:
                audio = pair[-1]
                mp4 = (
                    video.get("ext") == "mp4"
                    and (avc(video) or not video.get("vcodec"))
                    and (aac(audio) or (len(pair) == 1 and not video.get("acodec")))
                )
                candidates.append(
                    (
                        pair,
                        "mp4" if mp4 else "mkv" if len(pair) == 2 else "document",
                    )
                )
        if not candidates:
            continue
        fitting = [
            candidate
            for candidate in candidates
            if (file_size(candidate[0]) or 0)
            + (100_000 if len(candidate[0]) == 2 else 0)
            <= UPLOAD_LIMIT
        ]
        if not fitting:
            oversized.append(str(quality))
            continue
        pair, container = max(
            fitting,
            key=lambda item: (
                item[1] == "mp4",
                item[0][-1].get("acodec") != "none",
                number(item[0][0].get("tbr")),
                number(item[0][-1].get("abr")),
            ),
        )
        result[str(quality)] = {
            "ids": [fmt["format_id"] for fmt in pair],
            "container": container,
        }
    # Prefer native M4A to avoid transcoding. Extract MP3 for other audio streams.
    sources = audios + [fmt for fmt in videos if fmt.get("acodec") != "none"]
    if sources:
        fitting = [fmt for fmt in sources if (file_size((fmt,)) or 0) <= UPLOAD_LIMIT]
        if fitting:
            fmt = max(
                fitting,
                key=lambda item: (
                    item in audios and item.get("ext") == "m4a",
                    item in audios,
                    number(item.get("abr")),
                ),
            )
            container = "m4a" if fmt in audios and fmt.get("ext") == "m4a" else "mp3"
            result["audio"] = {"ids": [fmt["format_id"]], "container": container}
        else:
            oversized.append("audio")
    return result, oversized
