"""URL admission and format selection shared by the bot and worker."""

import re
from urllib.parse import parse_qs, urlsplit

FILE_LIMIT = 150_000_000
DURATION_LIMIT = 1200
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
        return "This video needs a login or is private. Try a public link."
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


EGRESS_DOMAINS = {
    "instagram": (
        "instagram.com",
        "cdninstagram.com",
        "fbcdn.net",
        "facebook.com",
        "fbsbx.com",
    ),
    "tiktok": (
        "tiktok.com",
        "tiktokv.com",
        "tiktokcdn.com",
        "tiktokcdn-us.com",
        "tiktokv.us",
        "byteoversea.com",
        "ibytedtos.com",
        "muscdn.com",
        "tiktokcdn-eu.com",
        "ttwstatic.com",
    ),
    "youtube": (
        "youtube.com",
        "youtu.be",
        "googlevideo.com",
        "ytimg.com",
        "youtubei.googleapis.com",
        "youtube-nocookie.com",
        "jnn-pa.googleapis.com",
    ),
}


def allowed_host(platform, hostname):
    host = hostname.lower().rstrip(".")
    return any(
        host == domain or host.endswith("." + domain)
        for domain in EGRESS_DOMAINS[platform]
    )


def allowed_media_url(platform, url):
    try:
        parsed = urlsplit(url)
        return (
            parsed.scheme == "https"
            and parsed.hostname is not None
            and parsed.netloc.lower() in {parsed.hostname, f"{parsed.hostname}:443"}
            and allowed_host(platform, parsed.hostname)
        )
    except (TypeError, ValueError):
        return False


def source_size(pair):
    sizes = [
        number(fmt.get("filesize")) or number(fmt.get("filesize_approx"))
        for fmt in pair
    ]
    return sum(sizes) if all(sizes) else None


def download_plans(info, platform):
    # Only use native HTTPS/DASH where the worker can police every network connection.
    allowed_formats = []
    for fmt in info.get("formats") or []:
        if not isinstance(fmt, dict):
            continue
        if (
            fmt.get("protocol") not in {"https", "http_dash_segments"}
            or fmt.get("has_drm")
            or not allowed_media_url(platform, fmt.get("url"))
            or fmt.get("ext") not in {"mp4", "m4a", "webm", "mov", "mkv"}
        ):
            continue
        # Raw format IDs can include characters used by yt-dlp's selector language.
        if not isinstance(fmt.get("format_id"), str):
            continue
        allowed_formats.append(fmt)

    audios = [
        fmt
        for fmt in allowed_formats
        if fmt.get("vcodec") == "none" and fmt.get("acodec") not in {None, "none"}
    ]
    audios.sort(
        key=lambda fmt: (fmt.get("ext") == "m4a", number(fmt.get("abr"))), reverse=True
    )
    videos = [
        fmt
        for fmt in allowed_formats
        if fmt.get("vcodec") != "none" and fmt["ext"] != "m4a"
    ]
    plans = []
    for video in videos:
        if video.get("acodec") == "none" and audios:
            pairs = [(video, audio) for audio in audios[:4]]
        else:
            pairs = [(video,)]
        for pair in pairs:
            size = source_size(pair)
            if size is not None and size > FILE_LIMIT:
                continue
            height = resolution(video)
            compatible = (
                video["ext"] == "mp4"
                and (avc(video) or not video.get("vcodec"))
                and (len(pair) == 1 or aac(pair[-1]))
            )
            container = (
                "mp4" if compatible else "mkv" if len(pair) > 1 else video["ext"]
            )
            # Prefer sound, then up to 1080p, and playable MP4 at equal resolution.
            rank = (
                pair[-1].get("acodec") != "none",
                height <= 1080,
                height if height <= 1080 else -height,
                compatible,
                number(video.get("tbr")),
            )
            plans.append((rank, pair, container, size))
    plans.sort(key=lambda item: item[0], reverse=True)
    # Try at most three distinct videos so a broken format cannot monopolize the queue.
    used = set()
    result = []
    for _, pair, container, size in plans:
        if pair[0]["format_id"] not in used:
            result.append((pair, container, size))
            used.add(pair[0]["format_id"])
        if len(result) == 3:
            break
    return result
