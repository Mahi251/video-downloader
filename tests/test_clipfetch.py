import asyncio
import json
import os
import ssl
import subprocess
import tempfile
import threading
import unittest
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import AsyncMock, patch

import aiohttp
from aiohttp import web
from yt_dlp import YoutubeDL

import bot
import worker
from media import (
    PLATFORMS,
    UPLOAD_LIMIT,
    audio_plan,
    normalize_url,
    reject_media,
    video_plans,
)

YOUTUBE = "https://www.youtube.com/watch?v=abcdefghijk"


def video(fid, width, height, **kwargs):
    return dict(
        {
            "format_id": fid,
            "url": f"https://cdn.example/{fid}.mp4",
            "protocol": "https",
            "width": width,
            "height": height,
            "ext": "mp4",
            "vcodec": "avc1",
            "acodec": "mp4a.40.2",
        },
        **kwargs,
    )


def audio(fid, **kwargs):
    return dict(
        {
            "format_id": fid,
            "url": f"https://cdn.example/{fid}.m4a",
            "protocol": "https",
            "ext": "m4a",
            "vcodec": "none",
            "acodec": "mp4a.40.2",
        },
        **kwargs,
    )


class MediaTests(unittest.TestCase):
    def test_allowlisted_urls(self):
        for raw, platform in [
            (YOUTUBE + "&list=discard", "youtube"),
            ("https://youtu.be/abcdefghijk?t=1", "youtube"),
            ("https://m.youtube.com/shorts/abcdefghijk", "youtube"),
            ("https://www.instagram.com/reel/Ab12_-/??", "instagram"),
            ("https://m.instagram.com/reels/Ab12_-/", "instagram"),
            ("https://www.tiktok.com/@abc/video/123", "tiktok"),
            ("https://vm.tiktok.com/Abcd/", "tiktok"),
            ("https://vt.tiktok.com/Abcd", "tiktok"),
            ("https://www.tiktok.com/t/Abcd/", "tiktok"),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(normalize_url(raw)[0], platform)

    def test_rejects_unsafe_urls_and_nonvideos(self):
        for raw in [
            "http://youtu.be/abcdefghijk",
            "https://www.youtube.com.evil.test/watch?v=abcdefghijk",
            "https://www.youtube.com@evil.test/watch?v=abcdefghijk",
            "https://x@youtu.be/abcdefghijk",
            "https://youtu.be:443/abcdefghijk",
            "https://127.0.0.1/",
            "file:///etc/passwd",
            "https://youtu.be%2fevil.test/abcdefghijk",
            "https://youtu.be\\@evil.test/abcdefghijk",
            "https://www.youtube.com/playlist?list=abc",
            YOUTUBE + "&v=12345678901",
            "https://www.instagram.com/p/AAAA/",
            "https://www.tiktok.com/@abc/photo/123",
            "https://www.tiktok.com/@abc/live",
            "https://vm.tiktok.com/../abc",
            YOUTUBE + "\nhttps://evil.test/",
        ]:
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                normalize_url(raw)

    def test_platform_matchers_in_pinned_downloader(self):
        for raw, name in [
            (YOUTUBE, "youtube"),
            ("https://www.instagram.com/reel/Ab12_-/", "Instagram"),
            ("https://www.tiktok.com/@abc/video/123", "TikTok"),
            ("https://vm.tiktok.com/Abcde/", "vm.tiktok"),
        ]:
            with self.subTest(raw=raw):
                platform, url = normalize_url(raw)
                with YoutubeDL({"allowed_extractors": PLATFORMS[platform][1]}) as dl:
                    self.assertEqual(
                        [ie.IE_NAME for ie in dl._ies.values() if ie.suitable(url)],
                        [name],
                    )
                    self.assertNotIn("Generic", dl._ies)

    def test_formats_portrait_and_size(self):
        info = {
            "formats": [
                video("18", 640, 360),
                video("22", 720, 1280),
                video("137", 1920, 1080, acodec="none", filesize=46_000_000, tbr=5000),
                video(
                    "smaller",
                    1920,
                    1080,
                    acodec="none",
                    filesize=4_000_000,
                    tbr=1500,
                ),
                audio("140", filesize=2_000_000),
                video("other", 1840, 3200, filesize=50_000_000),
                video("drm", 1920, 1080, has_drm=True, tbr=8000),
                video("bad+id", 1920, 1080, tbr=9000),
            ]
        }
        copies = {
            plan["height"]: plan["ids"]
            for plan in video_plans(info, 1080)
            if not plan.get("convert")
        }
        self.assertEqual(copies, {360: ["18"], 720: ["22"], 1080: ["smaller", "140"]})
        self.assertEqual(audio_plan(info)["container"], "m4a")

    def test_auto_720_and_automatic_quality_fallback(self):
        formats = {
            "formats": [
                video("hd", 720, 1280, filesize=2_000_000),
                video("mid", 960, 540, filesize=1_000_000),
                video("low", 640, 360, filesize=500_000),
                video("high", 1920, 1080, filesize=4_000_000),
                video("big", 720, 1280, filesize=60_000_000, tbr=8000),
            ]
        }
        plans = video_plans(formats, 720)
        self.assertEqual(
            [p["height"] for p in plans if not p.get("convert")], [720, 540, 360]
        )
        self.assertEqual(plans[0]["ids"], ["hd"])
        self.assertEqual(
            video_plans({"formats": formats["formats"][1:]}, 720)[0]["height"], 540
        )

    def test_original_and_live_checks(self):
        self.assertEqual(
            video_plans({"formats": [video("a1", 540, 960)]}, 720)[0]["height"], 540
        )
        self.assertIsNone(
            audio_plan({"formats": [video("22", 1280, 720, filesize=UPLOAD_LIMIT + 1)]})
        )
        for info in [
            {"live_status": "is_live"},
            {"has_drm": True},
            {"availability": "private"},
            {"_type": "playlist"},
        ]:
            self.assertTrue(reject_media(info))
        self.assertIsNone(
            reject_media({"live_status": "was_live", "availability": "unlisted"})
        )


class QuietHTTP(SimpleHTTPRequestHandler):
    def log_message(self, *_args):
        pass


class ActualMediaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temp.cleanup)
        cls.root = Path(cls.temp.name)
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-subj",
                "/CN=localhost",
                "-days",
                "1",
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
                "v.mp4",
                [
                    "-f",
                    "lavfi",
                    "-i",
                    "color=size=1920x1080:rate=15:color=blue",
                    "-c:v",
                    "libx264",
                    "-threads",
                    "2",
                ],
            ),
            ("a.m4a", ["-f", "lavfi", "-i", "sine=frequency=440", "-c:a", "aac"]),
            (
                "both.mp4",
                [
                    "-f",
                    "lavfi",
                    "-i",
                    "color=size=640x360:rate=15:color=blue",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440",
                    "-c:v",
                    "libx264",
                    "-threads",
                    "2",
                ],
            ),
        ]:
            subprocess.run(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    *source,
                    "-t",
                    "2",
                    str(cls.root / name),
                ],
                check=True,
            )
        cls.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), partial(QuietHTTP, directory=cls.root)
        )
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cls.root / "cert.pem", cls.root / "key.pem")
        cls.server.socket = ctx.wrap_socket(cls.server.socket, server_side=True)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.addClassCleanup(cls.server.server_close)
        cls.addClassCleanup(cls.thread.join)
        cls.addClassCleanup(cls.server.shutdown)

    def test_actual_ytdlp_mux_extract_and_native_audio(self):
        def extract(dl, _url, download):
            base = f"https://127.0.0.1:{self.server.server_port}"
            return dl.process_ie_result(
                {
                    "id": "offline-fixture",
                    "title": "Generated test source",
                    "formats": [
                        video("137", 1920, 1080, acodec="none", url=f"{base}/v.mp4"),
                        video("18", 640, 360, url=f"{base}/both.mp4"),
                        audio("140", url=f"{base}/a.m4a"),
                    ],
                },
                download=download,
            )

        for choice, extension, expected in [
            ("1080", "mp4", {"audio", "video"}),
            ("360", "mp4", {"audio", "video"}),
            ("audio", "m4a", {"audio"}),
            ("audio-mp3", "mp3", {"audio"}),
        ]:
            with self.subTest(choice=choice), tempfile.TemporaryDirectory() as job:
                paths = []
                config = worker.configure("node")
                config.update(
                    {
                        "logger": worker.QuietLogger(),
                        "nocheckcertificate": True,
                        "post_hooks": [paths.append],
                        "outtmpl": job + "/media.%(ext)s",
                    }
                )

                def fixture(dl, url, download, fixture_choice=choice):
                    info = extract(dl, url, download)
                    if fixture_choice == "audio-mp3":
                        info["formats"] = [
                            fmt for fmt in info["formats"] if fmt["format_id"] == "18"
                        ]
                    return info

                with (
                    patch.object(YoutubeDL, "extract_info", fixture),
                    YoutubeDL(config) as dl,
                ):
                    if choice.isdecimal():
                        output = Path(job) / "media.mp4"
                        worker.download_video(dl, YOUTUBE, int(choice), output)
                        paths.append(str(output))
                    else:
                        worker.download_audio(dl, YOUTUBE)
                self.assertEqual(paths, [job + "/media." + extension])
                ffprobe = subprocess.check_output(
                    ["ffprobe", "-v", "error", "-of", "json", "-show_streams", paths[0]]
                )
                streams = json.loads(ffprobe)["streams"]
                self.assertEqual({stream["codec_type"] for stream in streams}, expected)
                if choice == "1080":
                    self.assertEqual(
                        next(
                            s["height"] for s in streams if s["codec_type"] == "video"
                        ),
                        1080,
                    )
                self.assertEqual(len(list(Path(job).iterdir())), 1)

    def test_real_video_fallback_transcodes_to_720_mp4(self):
        def extract(_dl, _url, download):
            self.assertFalse(download)
            base = f"https://127.0.0.1:{self.server.server_port}"
            return {
                "id": "fixture",
                "title": "High-resolution fixture",
                "duration": 2,
                "formats": [
                    video("137", 1920, 1080, acodec="none", url=f"{base}/v.mp4"),
                    audio("140", url=f"{base}/a.m4a"),
                ],
            }

        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "media.mp4"
            config = worker.configure("node")
            config.update(logger=worker.QuietLogger(), nocheckcertificate=True)
            with (
                patch.object(YoutubeDL, "extract_info", extract),
                YoutubeDL(config) as dl,
            ):
                self.assertEqual(worker.download_video(dl, YOUTUBE, 720, output), 720)
            data = subprocess.check_output(
                ["ffprobe", "-v", "error", "-of", "json", "-show_streams", str(output)]
            )
            streams = json.loads(data)["streams"]
            self.assertEqual({item["codec_name"] for item in streams}, {"h264", "aac"})
            self.assertEqual(
                next(
                    item["height"] for item in streams if item["codec_type"] == "video"
                ),
                720,
            )
            self.assertEqual(list(Path(folder).iterdir()), [output])


def message(user, content, chat_type="private"):
    return {
        "message": {
            "from": {"id": user},
            "chat": {"id": user, "type": chat_type},
            "text": content,
        }
    }


def callback(user, menu, action, *, message_id=None):
    return {
        "callback_query": {
            "id": "query",
            "from": {"id": user},
            "message": {
                "message_id": message_id or menu.message_id,
                "chat": {"id": user, "type": "private"},
            },
            "data": f"{menu.token}:{action}",
        }
    }


class BotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.api = AsyncMock(spec=bot.Telegram)
        self.api.send.return_value = {"message_id": 45}
        self.app = bot.Bot(self.api, {123, 456}, "node")

    async def test_link_downloads_at_720_and_queues_other_users_in_order(self):
        gate = asyncio.Event()
        started = asyncio.Event()
        directories = []

        async def worker_stub(op, url, cwd, runtime, choice, on_event):
            self.assertEqual((op, url, choice), ("download", YOUTUBE, "720"))
            directories.append(cwd)
            started.set()
            await gate.wait()
            (cwd / "media.mp4").write_bytes(b"test")
            return {"file": "media.mp4", "height": 720}

        with patch.object(bot, "run_worker", side_effect=worker_stub) as run:
            await self.app.handle(message(999, YOUTUBE))
            await self.app.handle(message(123, YOUTUBE, "group"))
            self.api.send.assert_not_called()
            await self.app.handle(message(123, "Here is a video: " + YOUTUBE + "."))
            await asyncio.wait_for(started.wait(), 2)
            await self.app.handle(message(456, YOUTUBE))
            await self.app.handle(message(456, YOUTUBE))
            self.assertEqual(run.await_count, 1)
            self.assertEqual(len(self.app.pending), 1)
            self.api.answer.assert_not_awaited()
            self.api.send.assert_any_await(
                456, "You’re in line. I’ll send your video when it’s ready."
            )
            gate.set()
            await self.app.runner
            self.assertEqual(
                [call.args[0] for call in self.api.upload.await_args_list], [123, 456]
            )
            self.assertTrue(all(not path.exists() for path in directories))

    async def test_smaller_retry_after_telegram_rejects_size(self):
        choices = []
        locations = []

        async def worker_stub(op, url, cwd, runtime, choice, on_event):
            choices.append(choice)
            path = cwd / "media.mp4"
            path.write_bytes(b"fixture")
            locations.append(path)
            return {"file": path.name, "height": int(choice)}

        self.api.upload.side_effect = [bot.TelegramError(413, too_large=True), None]
        with patch.object(bot, "run_worker", side_effect=worker_stub):
            await self.app.handle(message(123, YOUTUBE))
            await self.app.runner
        self.assertEqual(choices, ["720", "480"])
        self.assertEqual(self.api.upload.await_count, 2)
        self.assertTrue(all(not path.exists() for path in locations))

    async def test_too_large_local_files_never_upload(self):
        async def oversize(op, url, cwd, runtime, choice, on_event):
            output = cwd / "media.mp4"
            with output.open("wb") as handle:
                handle.truncate(UPLOAD_LIMIT + 1)
            return {"file": output.name, "height": int(choice)}

        with patch.object(bot, "run_worker", side_effect=oversize):
            await self.app.handle(message(123, YOUTUBE))
            await self.app.runner
        self.api.upload.assert_not_awaited()
        self.assertIn("Try a shorter video", self.api.edit.call_args.args[-1])

    async def test_advanced_audio_and_retryable_download(self):
        attempts = []

        async def worker_stub(op, url, cwd, runtime, choice, on_event):
            attempts.append((choice, cwd))
            if len(attempts) == 1:
                raise bot.JobError("Connection failed", retryable=True)
            (cwd / "media.m4a").write_bytes(b"audio")
            return {"file": "media.m4a"}

        with patch.object(bot, "run_worker", side_effect=worker_stub):
            await self.app.handle(message(123, "/audio " + YOUTUBE))
            await self.app.runner
        self.assertEqual([choice for choice, _ in attempts], ["audio", "audio"])
        self.assertTrue(all(not cwd.exists() for _, cwd in attempts))
        self.assertEqual(self.api.upload.call_args.args[2], "audio")

    async def test_ambiguous_upload_is_never_repeated(self):
        async def worker_stub(op, url, cwd, runtime, choice, on_event):
            (cwd / "media.mp4").write_bytes(b"fixture")
            return {"file": "media.mp4", "height": 720}

        self.api.upload.side_effect = bot.TelegramError(0, reason="timeout")
        with patch.object(bot, "run_worker", side_effect=worker_stub):
            await self.app.handle(message(123, YOUTUBE))
            await self.app.runner
        self.api.upload.assert_awaited_once()
        self.assertIn("Check if your video arrived", self.api.edit.call_args.args[-1])

    async def test_cancelled_worker_kills_process_group_and_hides_secret(self):
        with tempfile.TemporaryDirectory() as directory:
            cwd = Path(directory)
            (cwd / "worker.py").write_text(
                "import os, pathlib, time\n"
                "assert 'TELEGRAM_BOT_TOKEN' not in os.environ\n"
                "pathlib.Path('pid').write_text(str(os.getpid()))\n"
                "time.sleep(60)\n"
            )
            with (
                patch.object(bot, "ROOT", cwd),
                patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "test-secret"}),
            ):
                task = asyncio.create_task(
                    bot.run_worker("download", YOUTUBE, cwd, "node", "720")
                )
                async with asyncio.timeout(5):
                    while not (cwd / "pid").exists():
                        await asyncio.sleep(0.02)
                pid = int((cwd / "pid").read_text())
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)

    async def test_streamed_multipart_and_telegram_size_rejection(self):
        received = []

        async def accept(request):
            reader = await request.multipart()
            async for part in reader:
                if part.filename:
                    count = 0
                    while chunk := await part.read_chunk(64 * 1024):
                        count += len(chunk)
                    received.append((part.name, part.filename, count))
                else:
                    received.append((part.name, None, bytes(await part.read())))
            return web.json_response({"ok": True, "result": {"message_id": 1}})

        async def reject(_request):
            return web.Response(status=413)

        runner = web.AppRunner(web.Application())
        runner.app.router.add_post("/sendAudio", accept)
        runner.app.router.add_post("/sendVideo", accept)
        runner.app.router.add_post("/rejected/sendVideo", reject)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = runner.addresses[0][1]
        async with aiohttp.ClientSession() as session:
            api = bot.Telegram(session, "fake")
            api.base = f"http://127.0.0.1:{port}/"
            with tempfile.TemporaryDirectory() as directory:
                audio_file = Path(directory) / "media.m4a"
                with audio_file.open("wb") as handle:
                    handle.truncate(46_000_000)
                await api.upload(123, audio_file, "audio")
                self.assertIn(("audio", "media.m4a", 46_000_000), received)
                self.assertFalse(any(part[0] == "protect_content" for part in received))
                video_file = Path(directory) / "media.mp4"
                video_file.write_bytes(b"synthetic-video")
                await api.upload(123, video_file, "720")
                self.assertIn(("video", "media.mp4", len(b"synthetic-video")), received)
                self.assertFalse(any(part[0] == "protect_content" for part in received))
                api.base = f"http://127.0.0.1:{port}/rejected/"
                with self.assertRaises(bot.TelegramError) as failure:
                    await api.upload(123, video_file, "720")
                self.assertTrue(failure.exception.too_large)


if __name__ == "__main__":
    unittest.main()
