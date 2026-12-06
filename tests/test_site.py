import asyncio
import ipaddress
import json
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer
from yt_dlp import YoutubeDL

import media
import server
from media import FILE_LIMIT, allowed_media_url, download_plans, normalize_url
from server import Downloads, create_app
from worker import PlatformDL, fetch_video, guard_dns

REEL = "https://www.instagram.com/reel/Dfw2NmKgRij/"
TIKTOK = "https://www.tiktok.com/@example/video/1234567890"
SHORT = "https://www.youtube.com/shorts/abcdefghijk"


class SecurityTests(unittest.TestCase):
    def test_platform_links_are_canonical_and_strip_tracking(self):
        self.assertEqual(normalize_url(REEL + "?igsh=abc"), ("instagram", REEL))
        self.assertEqual(normalize_url(TIKTOK + "?lang=en"), ("tiktok", TIKTOK))
        self.assertEqual(
            normalize_url(SHORT + "?si=x"),
            ("youtube", "https://www.youtube.com/watch?v=abcdefghijk"),
        )
        self.assertEqual(normalize_url("https://vm.tiktok.com/abcde/")[0], "tiktok")

    def test_arbitrary_urls_and_private_targets_are_rejected(self):
        for url in (
            "https://127.0.0.1/a",
            "http://youtube.com/watch?v=abcdefghijk",
            "https://youtube.com@127.0.0.1/watch?v=abcdefghijk",
            "https://example.org/video.mp4",
            "https://instagram.com.evil.org/reel/abc/",
            "file:///etc/passwd",
            "https://youtube.com:8443/watch?v=abcdefghijk",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                normalize_url(url)
        self.assertFalse(
            allowed_media_url("youtube", "https://googlevideo.com.evil.org/video")
        )
        self.assertFalse(
            allowed_media_url("instagram", "http://cdninstagram.com/video")
        )
        self.assertFalse(
            allowed_media_url("instagram", "https://user@cdninstagram.com/video")
        )

    def test_dns_guard_denies_non_443_and_filters_rebound_private_addresses(self):
        def record(ip):
            return (0, 0, 0, "", (ip, 443))

        public = record("8.8.8.8")
        unsafe = [
            record(ip)
            for ip in ("169.254.169.254", "127.0.0.1", "::ffff:10.0.0.1", "224.0.0.1")
        ]
        resolve = guard_dns("youtube", lambda *_: [*unsafe, public])
        self.assertEqual(resolve("r1.googlevideo.com", 443), [public])
        for host, port in (
            ("evil.org", 443),
            ("r1.googlevideo.com", 80),
            ("127.0.0.1", 443),
        ):
            with self.subTest(host=host, port=port), self.assertRaises(socket.gaierror):
                resolve(host, port)
        with self.assertRaises(socket.gaierror):
            guard_dns("youtube", lambda *_: unsafe)("r1.googlevideo.com", 443)
        self.assertTrue(ipaddress.ip_address(public[4][0]).is_global)

    def test_keeps_reels_without_dimensions_and_accepts_above_telegram_limit(self):
        media_url = "https://scontent.cdninstagram.com/video.mp4"
        fmt = {
            "format_id": "reel-1",
            "ext": "mp4",
            "protocol": "https",
            "url": media_url,
            "filesize": 62_000_000,
        }
        plans = download_plans({"formats": [fmt]}, "instagram")
        self.assertEqual(plans[0][1:], ("mp4", 62_000_000))
        self.assertFalse(
            download_plans(
                {"formats": [{**fmt, "filesize": FILE_LIMIT + 1}]}, "instagram"
            )
        )
        self.assertFalse(
            download_plans(
                {"formats": [{**fmt, "protocol": "m3u8_native"}]}, "instagram"
            )
        )


class WebsiteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.started = asyncio.Event()
        self.second = asyncio.Event()
        self.release = asyncio.Event()
        self.ran = []

        async def run(job, report):
            self.ran.append(job.platform)
            report({"progress": 40})
            if len(self.ran) == 1:
                self.started.set()
                await self.release.wait()
            else:
                self.second.set()
            (job.folder / "video.mp4").write_bytes(b"video fixture")
            return "video.mp4"

        self.client = TestClient(TestServer(create_app(run=run, revision="a" * 40)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def submit(self, url):
        return await self.client.post("/api/jobs", json={"url": url})

    async def test_queue_and_automatic_download_endpoint(self):
        accepted = await self.submit(REEL)
        self.assertEqual(accepted.status, 202)
        first = (await accepted.json())["id"]
        await asyncio.wait_for(self.started.wait(), 2)
        duplicate = await self.submit(REEL)
        self.assertEqual(duplicate.status, 409)
        next_request = await self.submit(TIKTOK)
        second = (await next_request.json())["id"]
        self.assertEqual(
            (await (await self.client.get(f"/api/jobs/{first}")).json())["progress"], 40
        )
        self.assertEqual(
            (await (await self.client.get(f"/api/jobs/{second}")).json())["state"],
            "queued",
        )
        self.assertEqual(self.ran, ["instagram"])
        self.release.set()
        await asyncio.wait_for(self.second.wait(), 2)
        ready = await (await self.client.get(f"/api/jobs/{first}")).json()
        response = await self.client.get(ready["download"])
        self.assertEqual(
            response.headers["Content-Disposition"],
            'attachment; filename="clipfetch.mp4"',
        )
        self.assertEqual(await response.read(), b"video fixture")
        self.assertEqual(self.ran, ["instagram", "tiktok"])

    async def test_health_home_invalid_and_cross_site_requests(self):
        async with self.client.get("/") as response:
            self.assertIn("Download a video.", await response.text())
            self.assertIn(
                "frame-ancestors 'none'", response.headers["Content-Security-Policy"]
            )
        async with self.client.get("/healthz") as response:
            self.assertEqual(response.headers["X-ClipFetch-Revision"], "a" * 12)
        async with await self.submit("https://127.0.0.1") as response:
            self.assertEqual(response.status, 400)
        async with self.client.post(
            "/api/jobs", json={"url": REEL}, headers={"Origin": "https://evil.test"}
        ) as response:
            self.assertEqual(response.status, 403)
        self.assertEqual(self.ran, [])

    async def test_user_friendly_errors_include_safe_diagnostic_codes(self):
        async def failed_download(job, report):
            report({"stage": "extraction_failed", "reason": "platform_restricted"})
            raise server.JobFailure("Try another public video.", "platform_restricted")

        async with TestClient(TestServer(create_app(run=failed_download))) as client:
            response = await client.post("/api/jobs", json={"url": SHORT})
            identifier = (await response.json())["id"]
            async with asyncio.timeout(2):
                while True:
                    status = await (await client.get(f"/api/jobs/{identifier}")).json()
                    if status["state"] == "failed":
                        break
                    await asyncio.sleep(0.01)
            self.assertEqual(status["reason"], "platform_restricted")
            self.assertEqual(status["stage"], "extraction_failed")
            self.assertEqual(status["message"], "Try another public video.")

    async def test_rate_limit_and_finished_file_cleanup(self):
        with tempfile.TemporaryDirectory() as folder:
            manager = Downloads(Path(folder), None)
            job = manager.submit("instagram", REEL, "test")
            with (
                patch("server.PER_USER_RATE", 1),
                self.assertRaises(server.web.HTTPTooManyRequests),
            ):
                manager.submit("tiktok", TIKTOK, "test")
            job.finished = time.monotonic() - server.FILE_TTL - 1
            (job.folder / "video.mp4").write_bytes(b"old")
            manager.expire()
            self.assertFalse(job.folder.exists())


class QuietHTTP(SimpleHTTPRequestHandler):
    def log_message(self, *_args):
        pass


class ActualMediaFixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        work = tempfile.TemporaryDirectory()
        cls.addClassCleanup(work.cleanup)
        cls.root = Path(work.name)
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-nodes",
                "-newkey",
                "rsa:2048",
                "-subj",
                "/CN=localhost",
                "-keyout",
                str(cls.root / "key.pem"),
                "-out",
                str(cls.root / "cert.pem"),
            ],
            check=True,
            capture_output=True,
        )
        for name, source in [
            (
                "video.mp4",
                ["-f", "lavfi", "-i", "color=size=360x640:rate=15", "-c:v", "libx264"],
            ),
            ("audio.m4a", ["-f", "lavfi", "-i", "sine=frequency=440", "-c:a", "aac"]),
            (
                "combined.mp4",
                [
                    "-f",
                    "lavfi",
                    "-i",
                    "color=size=360x640:rate=15",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440",
                    "-c:v",
                    "libx264",
                    "-c:a",
                    "aac",
                ],
            ),
        ]:
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-v",
                    "error",
                    *source,
                    "-threads",
                    "1",
                    "-t",
                    "1",
                    str(cls.root / name),
                ],
                check=True,
            )
        cls.httpd = ThreadingHTTPServer(
            ("127.0.0.1", 0), partial(QuietHTTP, directory=cls.root)
        )
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cls.root / "cert.pem", cls.root / "key.pem")
        cls.httpd.socket = ctx.wrap_socket(cls.httpd.socket, server_side=True)
        thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        thread.start()
        cls.addClassCleanup(cls.httpd.server_close)
        cls.addClassCleanup(thread.join)
        cls.addClassCleanup(cls.httpd.shutdown)

    def test_real_yt_dlp_files_and_ffmpeg_merge_for_platform_style_formats(self):
        fixture_origin = f"https://127.0.0.1:{self.httpd.server_port}"
        root = self.root

        class FixtureDL(PlatformDL):
            def __init__(self, params):
                super().__init__({**params, "nocheckcertificate": True})

            def urlopen(self, request):
                return YoutubeDL.urlopen(self, request)

            def extract_info(self, url, download=True):
                platform, _ = normalize_url(url)

                def fmt(fid, path, **fields):
                    return {
                        "format_id": fid,
                        "url": f"{fixture_origin}/{path}",
                        "protocol": "https",
                        "ext": path.split(".")[-1],
                        "filesize": (root / path).stat().st_size,
                        **fields,
                    }

                if platform == "youtube":
                    formats = [
                        fmt(
                            "video-id",
                            "video.mp4",
                            width=360,
                            height=640,
                            vcodec="avc1",
                            acodec="none",
                        ),
                        fmt("audio-id", "audio.m4a", vcodec="none", acodec="mp4a"),
                    ]
                else:
                    dimensions = (
                        {} if platform == "instagram" else {"width": 360, "height": 640}
                    )
                    formats = [fmt("version:1", "combined.mp4", **dimensions)]
                return {
                    "id": "fixture",
                    "title": "Generated clip",
                    "duration": 1,
                    "formats": formats,
                }

        def fixture_plans(info, name):
            with patch.object(media, "allowed_media_url", return_value=True):
                return download_plans(info, name)

        original = Path.cwd()
        for link in (REEL, TIKTOK, SHORT):
            platform, url = normalize_url(link)
            with (
                self.subTest(platform=platform),
                tempfile.TemporaryDirectory() as folder,
            ):
                try:
                    import os

                    os.chdir(folder)
                    filename = fetch_video(
                        platform, url, downloader=FixtureDL, plans_for=fixture_plans
                    )
                    result = subprocess.check_output(
                        [
                            "ffprobe",
                            "-v",
                            "error",
                            "-of",
                            "json",
                            "-show_streams",
                            filename,
                        ]
                    )
                    self.assertEqual(
                        {x["codec_type"] for x in json.loads(result)["streams"]},
                        {"video", "audio"},
                    )
                    self.assertEqual(
                        list(Path(folder).iterdir()), [Path(folder) / filename]
                    )
                finally:
                    os.chdir(original)
