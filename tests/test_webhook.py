import asyncio
import os
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer
from test_clipfetch import YOUTUBE, callback, message

from bot import Telegram, TelegramError
from server import SECRET_HEADER, WEBHOOK_PATH, Config, create_app
from worker import guard_media_dns

TELEGRAM_ID = 1234567890
FAKE_TOKEN = "123456:abcdefghijklmnopqrstuvwxyz"
SECRET = "webhook-secret-for-tests"
HEADERS = {SECRET_HEADER: SECRET}


class WebhookTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.config = Config(
            FAKE_TOKEN,
            SECRET,
            "https://clipfetch.onrender.com" + WEBHOOK_PATH,
            TELEGRAM_ID,
            10001,
            self.root,
        )
        self.api = AsyncMock(spec=Telegram)
        self.api.send.return_value = {"message_id": 45}
        self.api.request.return_value = True

    async def start(self, register=False):
        app = create_app(
            self.config, api_factory=lambda *_: self.api, register=register
        )
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    async def post(self, client, update, update_id=10, headers=HEADERS):
        async with client.post(
            WEBHOOK_PATH,
            json={"update_id": update_id, **update},
            headers=headers,
        ) as resp:
            return resp.status

    async def test_health_secret_validation_bad_payload_and_access(self):
        client = await self.start()
        async with client.get("/healthz") as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(await resp.text(), "ok\n")
        self.assertEqual(
            await self.post(client, message(TELEGRAM_ID, "/start"), headers={}), 403
        )
        self.assertEqual(
            await self.post(
                client,
                message(TELEGRAM_ID, "/start"),
                headers={SECRET_HEADER: "wrong-secret"},
            ),
            403,
        )
        self.assertEqual(await self.post(client, {}, update_id=True), 400)
        self.assertEqual(await self.post(client, {"message": None}), 400)
        async with client.post(
            WEBHOOK_PATH,
            data=b"{" + b"x" * (70 * 1024),
            headers={**HEADERS, "Content-Type": "application/json"},
        ) as resp:
            self.assertEqual(resp.status, 413)
        self.assertEqual(await self.post(client, message(123, "/start")), 200)
        self.assertEqual(
            await self.post(client, message(TELEGRAM_ID, "/start", "group"), 11), 200
        )
        self.api.send.assert_not_awaited()

    async def test_registers_webhook_without_discarding_updates(self):
        client = await self.start(register=True)
        await client.get("/healthz")
        self.api.request.assert_awaited_once_with(
            "setWebhook",
            {
                "url": self.config.webhook_url,
                "secret_token": SECRET,
                "max_connections": 1,
                "allowed_updates": ["message", "callback_query"],
                "drop_pending_updates": False,
            },
        )

    async def test_duplicate_delivery_runs_once_even_after_message_throttle(self):
        client = await self.start()
        with patch("server.DELIVERY_TTL", 60):
            # Delivery time and the chat throttle share the fake clock.
            self.assertEqual(
                await self.post(client, message(TELEGRAM_ID, "/start")), 200
            )
            self.assertEqual(
                await self.post(client, message(TELEGRAM_ID, "/start")), 200
            )
        self.api.send.assert_awaited_once()

    async def test_transient_api_failure_requests_telegram_retry(self):
        client = await self.start()
        self.api.send.side_effect = [TelegramError(0), {"message_id": 45}]
        self.assertEqual(await self.post(client, message(TELEGRAM_ID, "/start")), 503)
        self.assertEqual(await self.post(client, message(TELEGRAM_ID, "/start")), 200)
        self.assertEqual(await self.post(client, message(TELEGRAM_ID, "/start")), 200)
        self.assertEqual(self.api.send.await_count, 2)

    async def test_in_flight_duplicate_gets_retry_until_processed(self):
        client = await self.start()
        started = asyncio.Event()
        release = asyncio.Event()

        async def send(*_args):
            started.set()
            await release.wait()
            return {"message_id": 45}

        self.api.send.side_effect = send
        update = message(TELEGRAM_ID, "/start")
        initial = asyncio.create_task(self.post(client, update))
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
            self.assertEqual(await self.post(client, update), 503)
        finally:
            release.set()
            self.assertEqual(await initial, 200)
        self.assertEqual(await self.post(client, update), 200)
        self.api.send.assert_awaited_once()

    async def test_shutdown_cleans_job_and_restart_rejects_old_menu(self):
        old = self.root / "job-stale"
        old.mkdir()
        (old / "leftover.part").write_bytes(b"incomplete")
        client = await self.start()
        self.assertFalse(old.exists())
        self.assertEqual(await self.post(client, message(TELEGRAM_ID, YOUTUBE)), 200)
        data = self.api.send.call_args.args[2][0][0]["callback_data"]
        menu = type(
            "FixtureMenu", (), {"message_id": 45, "token": data.partition(":")[0]}
        )
        update = callback(TELEGRAM_ID, menu, "check")
        started = asyncio.Event()
        directories = []

        async def stalled_worker(_op, _url, cwd, _runtime):
            directories.append(cwd)
            (cwd / "media.part").write_bytes(b"test")
            started.set()
            await asyncio.Future()

        with patch("bot.run_worker", side_effect=stalled_worker) as worker:
            self.assertEqual(await self.post(client, update, 11), 200)
            await asyncio.wait_for(started.wait(), timeout=2)
            self.assertEqual(await self.post(client, update, 11), 200)
            worker.assert_awaited_once()
            await client.close()
        self.assertTrue(all(not item.exists() for item in directories))
        self.assertIn("restarting", self.api.edit.call_args.args[-1].lower())
        restarted = await self.start()
        self.assertEqual(await self.post(restarted, update, 11), 200)
        self.assertIn("restarted", self.api.answer.call_args.args[-1])

    async def test_cold_callback_falls_back_to_chat_if_callback_expired(self):
        client = await self.start()
        self.api.answer.side_effect = TelegramError(400)
        menu = type("FixtureMenu", (), {"message_id": 45, "token": "old-menu"})
        update = callback(TELEGRAM_ID, menu, "check")
        self.assertEqual(await self.post(client, update), 200)
        self.assertEqual(await self.post(client, update), 200)
        self.api.send.assert_awaited_once()
        self.assertIn("Send the link again", self.api.send.call_args.args[-1])

    def test_environment_port_and_base64_seed(self):
        with patch.dict(
            os.environ,
            {
                "TELEGRAM_BOT_TOKEN": FAKE_TOKEN,
                "TELEGRAM_WEBHOOK_SECRET_SEED": "ABc1+Z=/" * 6,
                "RENDER_EXTERNAL_URL": "https://example.onrender.com",
                "PORT": "12345",
                "TELEGRAM_ALLOWED_IDS": str(TELEGRAM_ID),
            },
            clear=True,
        ):
            config = Config.from_environment()
            self.assertEqual(config.port, 12345)
            self.assertEqual(config.user_id, TELEGRAM_ID)
            self.assertRegex(config.webhook_secret, r"^[0-9a-f]{64}$")
            self.assertNotIn(FAKE_TOKEN, repr(config))
            self.assertNotIn(config.webhook_secret, repr(config))

    def test_media_network_guard_filters_private_and_mapped_addresses(self):
        def record(ip):
            return (0, 0, 0, "", (ip, 443))

        public = record("8.8.8.8")
        unsafe = [
            record("192.168.1.2"),
            record("127.0.0.1"),
            record("169.254.169.254"),
            record("::ffff:10.0.0.1"),
            record("224.0.0.1"),
        ]
        self.assertEqual(
            guard_media_dns(lambda *_: [public, *unsafe])("example"), [public]
        )
        with self.assertRaises(socket.gaierror):
            guard_media_dns(lambda *_: unsafe)("example")
