"""Regression tests for the low-risk hardening pass."""
import hashlib
import hmac
import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "test-service-key")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456:TEST_TOKEN")

from aiogram.exceptions import TelegramRetryAfter
from fastapi.testclient import TestClient

import bot
import http_clients
import main


ROOT = Path(__file__).resolve().parent.parent
SECRET = "app-secret-value"


def meta_signature(body: bytes, secret: str = SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


class FakeBotSession:
    async def close(self):
        pass


class FakeTelegramBot:
    def __init__(self):
        self.session = FakeBotSession()
        self.webhooks = []

    async def set_webhook(self, url, **kwargs):
        self.webhooks.append((url, kwargs))

    async def delete_webhook(self):
        pass


class MetaSignatureTests(unittest.TestCase):
    def setUp(self):
        main._admin_failed_attempts.clear()

    def test_valid_signature_is_accepted(self):
        body = b'{"object":"whatsapp_business_account"}'
        with patch.object(main, "WHATSAPP_APP_SECRET", SECRET), \
             patch.object(main, "handle_whatsapp_webhook", AsyncMock()) as handler:
            response = TestClient(main.app).post(
                "/webhook/whatsapp",
                content=body,
                headers={"X-Hub-Signature-256": meta_signature(body), "Content-Type": "application/json"},
            )
        self.assertEqual(response.status_code, 200)
        handler.assert_awaited_once()

    def test_missing_signature_is_rejected(self):
        body = b'{"object":"whatsapp_business_account"}'
        with patch.object(main, "WHATSAPP_APP_SECRET", SECRET), \
             patch.object(main, "handle_whatsapp_webhook", AsyncMock()) as handler:
            response = TestClient(main.app).post(
                "/webhook/whatsapp", content=body, headers={"Content-Type": "application/json"}
            )
        self.assertEqual(response.status_code, 403)
        handler.assert_not_awaited()

    def test_wrong_secret_is_rejected(self):
        body = b'{"object":"whatsapp_business_account"}'
        with patch.object(main, "WHATSAPP_APP_SECRET", SECRET), \
             patch.object(main, "handle_whatsapp_webhook", AsyncMock()) as handler:
            response = TestClient(main.app).post(
                "/webhook/whatsapp",
                content=body,
                headers={"X-Hub-Signature-256": meta_signature(body, "wrong-secret")},
            )
        self.assertEqual(response.status_code, 403)
        handler.assert_not_awaited()

    def test_tampered_body_is_rejected(self):
        original = b'{"object":"whatsapp_business_account"}'
        tampered = b'{"object":"whatsapp_business_account","tainted":true}'
        with patch.object(main, "WHATSAPP_APP_SECRET", SECRET), \
             patch.object(main, "handle_whatsapp_webhook", AsyncMock()) as handler:
            response = TestClient(main.app).post(
                "/webhook/whatsapp",
                content=tampered,
                headers={"X-Hub-Signature-256": meta_signature(original)},
            )
        self.assertEqual(response.status_code, 403)
        handler.assert_not_awaited()

    def test_unset_secret_accepts_as_before(self):
        body = b'{"object":"whatsapp_business_account"}'
        with patch.object(main, "WHATSAPP_APP_SECRET", None), \
             patch.object(main, "handle_whatsapp_webhook", AsyncMock()) as handler:
            response = TestClient(main.app).post("/webhook/whatsapp", content=body)
        self.assertEqual(response.status_code, 200)
        handler.assert_awaited_once()

    def test_get_verification_route_is_unchanged(self):
        with patch.object(main.os, "getenv", side_effect=lambda key, *a: "verify-token" if key == "WHATSAPP_VERIFY_TOKEN" else a[0] if a else None):
            response = TestClient(main.app).get(
                "/webhook/whatsapp",
                params={"hub.mode": "subscribe", "hub.verify_token": "verify-token", "hub.challenge": "challenge-123"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.text, "challenge-123")


class TelegramSecretTests(unittest.IsolatedAsyncioTestCase):
    def test_valid_and_invalid_secret_headers(self):
        with patch.object(main, "TELEGRAM_WEBHOOK_SECRET", "telegram-secret"), \
             patch.object(main.dp, "feed_update", AsyncMock()) as feed:
            client = TestClient(main.app)
            good = client.post(
                "/webhook", json={"update_id": 1},
                headers={"X-Telegram-Bot-Api-Secret-Token": "telegram-secret"},
            )
            bad = client.post(
                "/webhook", json={"update_id": 2},
                headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"},
            )
        self.assertEqual(good.status_code, 200)
        self.assertEqual(bad.status_code, 403)
        self.assertEqual(feed.await_count, 1)

    def test_unset_secret_accepts_requests(self):
        with patch.object(main, "TELEGRAM_WEBHOOK_SECRET", None), \
             patch.object(main.dp, "feed_update", AsyncMock()) as feed:
            response = TestClient(main.app).post("/webhook", json={"update_id": 1})
        self.assertEqual(response.status_code, 200)
        feed.assert_awaited_once()

    def test_delivery_webhook_checks_secret(self):
        delivery_bot = FakeTelegramBot()
        with patch.object(main, "TELEGRAM_WEBHOOK_SECRET", "telegram-secret"), \
             patch.object(main, "delivery_bots", {"r1": delivery_bot}), \
             patch.object(main.dp, "feed_update", AsyncMock()) as feed:
            client = TestClient(main.app)
            bad = client.post(
                "/webhook/delivery/r1", json={"update_id": 1},
                headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"},
            )
            good = client.post(
                "/webhook/delivery/r1", json={"update_id": 2},
                headers={"X-Telegram-Bot-Api-Secret-Token": "telegram-secret"},
            )
        self.assertEqual(bad.status_code, 403)
        self.assertEqual(good.status_code, 200)
        feed.assert_awaited_once()

    async def test_startup_registers_secret_and_warns_when_unset(self):
        shared = FakeTelegramBot()
        delivery = FakeTelegramBot()
        with patch.object(main, "TELEGRAM_WEBHOOK_SECRET", "telegram-secret"), \
             patch.object(main, "WHATSAPP_APP_SECRET", SECRET), \
             patch.object(main, "bot", shared), \
             patch.object(main, "load_delivery_bots", AsyncMock()), \
             patch.object(main, "delivery_bots", {"r1": delivery}), \
             patch.object(main, "scheduler", MagicMock()), \
             patch.object(main, "ping_n8n_periodically", AsyncMock()), \
             patch.object(main.logger, "warning") as warning:
            await main.on_startup()

        self.assertEqual(shared.webhooks[0][1]["secret_token"], "telegram-secret")
        self.assertEqual(delivery.webhooks[0][1]["secret_token"], "telegram-secret")
        warning.assert_not_called()

        with patch.object(main, "TELEGRAM_WEBHOOK_SECRET", None), \
             patch.object(main, "WHATSAPP_APP_SECRET", None), \
             patch.object(main, "bot", FakeTelegramBot()), \
             patch.object(main, "load_delivery_bots", AsyncMock()), \
             patch.object(main, "delivery_bots", {}), \
             patch.object(main, "scheduler", MagicMock()), \
             patch.object(main, "ping_n8n_periodically", AsyncMock()), \
             patch.object(main.logger, "warning") as warning:
            await main.on_startup()

        messages = [call.args[0] for call in warning.call_args_list]
        self.assertIn("WhatsApp signature verification disabled: WHATSAPP_APP_SECRET not set", messages)
        self.assertIn("Telegram webhook secret verification disabled: TELEGRAM_WEBHOOK_SECRET not set", messages)


class AdminLimiterTests(unittest.TestCase):
    def test_five_failures_then_429_but_correct_key_always_works(self):
        main._admin_failed_attempts.clear()
        headers = {"X-Admin-Key": "wrong", "X-Forwarded-For": "203.0.113.9, 10.0.0.1"}
        client = TestClient(main.app)
        with patch.object(main, "ADMIN_API_KEY", "correct-key"):
            statuses = [
                client.post("/admin/paystack/subaccount/r1", headers=headers).status_code
                for _ in range(5)
            ]
            throttled = client.post("/admin/paystack/subaccount/r1", headers=headers)
            with patch.object(main, "create_paystack_subaccount", AsyncMock(return_value={"subaccount_code": "ACCT_1"})):
                allowed = client.post(
                    "/admin/paystack/subaccount/r1",
                    headers={"X-Admin-Key": "correct-key", "X-Forwarded-For": "203.0.113.9"},
                )
        self.assertEqual(statuses, [401] * 5)
        self.assertEqual(throttled.status_code, 429)
        self.assertIn("Retry-After", throttled.headers)
        self.assertEqual(allowed.status_code, 200)
        self.assertEqual(allowed.json()["subaccount_code"], "ACCT_1")

    def test_forwarded_for_is_trusted_as_client_key(self):
        main._admin_failed_attempts.clear()
        with patch.object(main, "ADMIN_API_KEY", "correct-key"):
            client = TestClient(main.app)
            for _ in range(5):
                client.post("/admin/reload-delivery-bots", headers={
                    "X-Admin-Key": "wrong", "X-Forwarded-For": "198.51.100.7"
                })
            assert "198.51.100.7" in main._admin_failed_attempts
            other = client.post("/admin/reload-delivery-bots", headers={
                "X-Admin-Key": "wrong", "X-Forwarded-For": "198.51.100.8"
            })
        self.assertEqual(other.status_code, 401)


class MigrationTests(unittest.TestCase):
    def test_migration_only_creates_non_unique_indexes(self):
        text = (ROOT / "migrations" / "018_Add_Performance_Indexes.sql").read_text()
        statements = [
            statement.strip()
            for statement in "".join(
                line for line in text.splitlines(True) if not line.strip().startswith("--")
            ).split(";")
            if statement.strip()
        ]
        self.assertTrue(statements)
        for statement in statements:
            self.assertTrue(statement.upper().startswith("CREATE INDEX IF NOT EXISTS"), statement)
            self.assertNotIn("UNIQUE", statement.upper())
            self.assertNotIn("CONCURRENTLY", statement.upper())


class SharedClientLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_clients_created_on_startup_and_closed_on_shutdown(self):
        shared = FakeTelegramBot()
        with patch.object(main, "TELEGRAM_WEBHOOK_SECRET", None), \
             patch.object(main, "WHATSAPP_APP_SECRET", SECRET), \
             patch.object(main, "bot", shared), \
             patch.object(main, "load_delivery_bots", AsyncMock()), \
             patch.object(main, "delivery_bots", {}), \
             patch.object(main, "scheduler", MagicMock()), \
             patch.object(main, "ping_n8n_periodically", AsyncMock()):
            await main.on_startup()
            self.assertIsNotNone(http_clients.get_meta_client())
            self.assertIsNotNone(http_clients.get_paystack_client())
            self.assertIsNotNone(http_clients.get_n8n_client())

            with patch.object(main, "bot", shared):
                await main.on_shutdown()

        clients = (
            http_clients._meta_client,
            http_clients._paystack_client,
            http_clients._n8n_client,
        )
        self.assertEqual(clients, (None, None, None))

    async def test_timeouts_and_injection_points(self):
        client = http_clients.get_meta_client()
        self.assertEqual(client.timeout.connect, 5.0)
        self.assertEqual(client.timeout.read, 15.0)
        self.assertEqual(client.timeout.write, 10.0)
        self.assertEqual(client.timeout.pool, 5.0)

        fake = object()
        http_clients.set_paystack_client(fake)
        self.assertIs(http_clients.get_paystack_client(), fake)
        http_clients.set_paystack_client(None)
        await http_clients.close_shared_clients()


class PruneJobTests(unittest.IsolatedAsyncioTestCase):
    async def test_prune_deletes_in_batches_and_handles_empty_table(self):
        class FakeQuery:
            def __init__(self, state):
                self.state = state
                self.is_delete = False

            def select(self, *args, **kwargs):
                self.is_delete = False
                return self

            def delete(self):
                self.is_delete = True
                return self

            def lt(self, *args, **kwargs):
                return self

            def limit(self, *args, **kwargs):
                return self

            def in_(self, column, ids):
                self.state.deletes.append(ids)
                return self

            def execute(self):
                if self.is_delete:
                    return SimpleNamespace(data=[])
                index = min(self.state.selects, len(self.state.batches) - 1)
                count = self.state.batches[index]
                self.state.selects += 1
                return SimpleNamespace(data=[
                    {"message_id": f"msg-{index}-{number}"} for number in range(count)
                ])

        class FakeSupabase:
            def __init__(self, batches):
                self.batches = batches
                self.deletes = []
                self.selects = 0

            def table(self, name):
                self.assert_table(name)
                return FakeQuery(self)

            def assert_table(self, name):
                assert name == "whatsapp_processed_messages"

        state = FakeSupabase([1000, 2])
        with patch.object(main, "supabase", state), patch.object(main.logger, "info") as info:
            removed = await main.prune_whatsapp_processed_messages()
        self.assertEqual(removed, 1002)
        self.assertEqual([len(chunk) for chunk in state.deletes], [100] * 10 + [2])
        info.assert_called_with("Pruned %s WhatsApp processed message rows older than 30 days", 1002)

        empty = FakeSupabase([0])
        with patch.object(main, "supabase", empty):
            removed = await main.prune_whatsapp_processed_messages()
        self.assertEqual(removed, 0)
        self.assertEqual(empty.deletes, [])


class RetryAfterTests(unittest.IsolatedAsyncioTestCase):
    async def test_helper_retries_once(self):
        calls = []

        async def flaky(*args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                raise TelegramRetryAfter(method="sendMessage", message="retry", retry_after=99)
            return "sent"

        with patch.object(bot.asyncio, "sleep", AsyncMock()) as sleep:
            result = await bot.call_with_retry_after(flaky, "chat", text="hello")
        self.assertEqual(result, "sent")
        self.assertEqual(len(calls), 2)
        sleep.assert_awaited_once_with(10)

    async def test_helper_gives_up_after_second_retry_after(self):
        async def always_busy():
            raise TelegramRetryAfter(method="sendMessage", message="retry", retry_after=0)

        with patch.object(bot.asyncio, "sleep", AsyncMock()):
            result = await bot.call_with_retry_after(always_busy)
        self.assertIs(result, bot._RETRY_AFTER_FAILED)


if __name__ == "__main__":
    unittest.main()
