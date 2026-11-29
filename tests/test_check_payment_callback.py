"""Check payment callback: immediate ack, bounded work, visible failures,
single-use taps, and one handler shared by shared and delivery bot updates."""
import asyncio
import os
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "test-service-key")

from aiogram.types import CallbackQuery, Chat, Message, Update, User

import bot as bot_module

ORDER_ID = "order-12345678"
ERROR_TEXT = "We could not check your payment right now. Try again in a minute or send /status."


class Result:
    def __init__(self, data):
        self.data = data


class Query:
    def __init__(self, database, table_name):
        self.database = database
        self.table_name = table_name
        self.filters = {}

    def select(self, *_args):
        return self

    def eq(self, key, value):
        self.filters[key] = value
        return self

    def execute(self):
        self.database.events.append(("db", self.table_name))
        rows = self.database.tables.get(self.table_name, [])
        return Result([
            dict(row) for row in rows
            if all(row.get(key) == value for key, value in self.filters.items())
        ])


class FakeDB:
    def __init__(self, payment_status="pending", order_status="pending", events=None):
        self.events = events if events is not None else []
        self.tables = {
            "orders": [{
                "id": ORDER_ID, "restaurant_id": "restaurant-1",
                "telegram_user_id": 42, "order_channel": "telegram",
                "order_status": order_status, "order_type": "delivery",
                "dispatch_sent_at": None, "payment_method": "Paystack",
                "payment_status": "confirmed" if payment_status == "confirmed" else "pending",
            }],
            "payments": [{
                "order_id": ORDER_ID, "restaurant_id": "restaurant-1",
                "paystack_reference": ORDER_ID, "status": payment_status,
                "amount": "250.00", "account_name": "Transfer Account",
                "account_number": "0123456789", "bank_name": "Test Bank",
                "expires_at": "2099-01-01T00:30:00Z",
            }],
        }

    def table(self, name):
        return Query(self, name)


class FakeBot:
    id = 123

    def __init__(self, events):
        self.events = events
        self.edit_message_text = AsyncMock(side_effect=self._edit)
        self.send_message = AsyncMock()

    async def _edit(self, *args, **kwargs):
        self.events.append(("edit", kwargs.get("text")))
        return True


class FakeMessage:
    def __init__(self, bot, events):
        self.chat = SimpleNamespace(id=42)
        self.message_id = 7
        self.text = "Transfer details"
        self.caption = None
        self.photo = None
        self.bot = bot
        self.events = events
        self.answer = AsyncMock()

    async def answer(self, text, **_kwargs):
        self.events.append(("reply", text))


class FakeCallback:
    def __init__(self, events=None, user_id=42):
        self.data = f"pcheck_{ORDER_ID}"
        self.from_user = SimpleNamespace(id=user_id)
        self.events = events if events is not None else []
        self.bot = FakeBot(self.events)
        self.message = FakeMessage(self.bot, self.events)
        self.answer = AsyncMock(side_effect=self._answer)

    async def _answer(self, text, **_kwargs):
        self.events.append(("answer", text))


def aiogram_update():
    user = User(id=42, is_bot=False, first_name="Tester")
    chat = Chat(id=42, type="private")
    message = Message(
        message_id=7, date=datetime.now(timezone.utc), chat=chat,
        text="Transfer details",
    )
    callback = CallbackQuery(
        id="cb1", from_user=user, chat_instance="ci",
        data=f"pcheck_{ORDER_ID}", message=message,
    )
    return Update(update_id=1, callback_query=callback)


class CheckPaymentCallbackTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        bot_module._PAYMENT_CHECK_IN_PROGRESS.clear()

    def tearDown(self):
        bot_module._PAYMENT_CHECK_IN_PROGRESS.clear()

    async def test_callback_is_answered_before_any_io(self):
        events = []
        db, callback = FakeDB(events=events), FakeCallback(events)
        with patch.object(bot_module, "supabase", db), \
             patch("main.confirm_paystack_payment", AsyncMock()):
            await bot_module.check_instant_transfer(callback)
        self.assertEqual(events[0], ("answer", "Checking payment..."))
        self.assertTrue(any(event[0] == "db" for event in events[1:]))

    async def test_slow_verification_times_out_and_releases_flag(self):
        db, events = FakeDB(), []
        callback = FakeCallback(events)
        started = asyncio.Event()

        async def slow_verify(*_args, **_kwargs):
            started.set()
            await asyncio.sleep(1)
            return {"status": "pending"}

        with patch.object(bot_module, "_PAYMENT_CHECK_TIMEOUT", 0.05), \
             patch.object(bot_module, "supabase", db), \
             patch("main.confirm_paystack_payment", slow_verify), \
             self.assertLogs(level="WARNING") as logs:
            await bot_module.check_instant_transfer(callback)
        self.assertTrue(started.is_set())
        self.assertEqual(callback.message.answer.await_args.args[0], ERROR_TEXT)
        self.assertIn(ORDER_ID, " ".join(logs.output))
        self.assertIn("TimeoutError", " ".join(logs.output))
        self.assertNotIn(ORDER_ID, bot_module._PAYMENT_CHECK_IN_PROGRESS)

    async def test_exception_ends_with_error_message(self):
        db, events = FakeDB(), []
        callback = FakeCallback(events)
        with patch.object(bot_module, "supabase", db), \
             patch("main.confirm_paystack_payment", AsyncMock(side_effect=RuntimeError("boom"))), \
             self.assertLogs(level="WARNING") as logs:
            await bot_module.check_instant_transfer(callback)
        self.assertEqual(callback.message.answer.await_args.args[0], ERROR_TEXT)
        joined = " ".join(logs.output)
        self.assertIn(ORDER_ID, joined)
        self.assertIn("RuntimeError", joined)
        self.assertNotIn("boom", joined)
        self.assertNotIn(ORDER_ID, bot_module._PAYMENT_CHECK_IN_PROGRESS)

    async def test_second_tap_during_check_is_ignored(self):
        db = FakeDB()
        first, second = FakeCallback(), FakeCallback()
        started, release = asyncio.Event(), asyncio.Event()

        async def blocking_verify(*_args, **_kwargs):
            started.set()
            await release.wait()
            return {"status": "pending"}

        with patch.object(bot_module, "supabase", db), \
             patch("main.confirm_paystack_payment", blocking_verify):
            task = asyncio.create_task(bot_module.check_instant_transfer(first))
            await asyncio.wait_for(started.wait(), 2)
            await bot_module.check_instant_transfer(second)
            self.assertEqual(second.answer.await_args_list[-1].args[0], "Still checking...")
            release.set()
            await task
        self.assertNotIn(ORDER_ID, bot_module._PAYMENT_CHECK_IN_PROGRESS)

    async def test_final_status_removes_button_with_tolerant_edit(self):
        db, events = FakeDB(payment_status="confirmed", order_status="preparing"), []
        callback = FakeCallback(events)
        with patch.object(bot_module, "supabase", db), \
             patch("main.confirm_paystack_payment", AsyncMock()):
            await bot_module.check_instant_transfer(callback)
        edit = callback.bot.edit_message_text
        edit.assert_awaited_once()
        self.assertIsNone(edit.await_args.kwargs["reply_markup"])
        self.assertIn("being prepared", edit.await_args.kwargs["text"].lower())
        self.assertEqual(callback.answer.await_args_list[-1].args[0],
                         bot_module.build_order_status_text(
                             db.tables["orders"][0], db.tables["payments"][0], "telegram"))

    async def test_one_handler_registered_for_shared_and_delivery_bots(self):
        registered = [
            handler for handler in bot_module.dp.callback_query.handlers
            if handler.callback is bot_module.check_instant_transfer
        ]
        self.assertEqual(len(registered), 1)

        answer = AsyncMock()
        db = FakeDB(payment_status="confirmed")
        with patch.object(bot_module, "supabase", db), \
             patch.object(CallbackQuery, "answer", answer):
            for fixture in ("shared", "delivery"):
                with self.subTest(fixture=fixture):
                    extra = ({"delivery_restaurant_id": "restaurant-1"}
                             if fixture == "delivery" else {})
                    fake_bot = FakeBot([])
                    await bot_module.dp.feed_update(
                        bot=fake_bot, update=aiogram_update(), **extra
                    )
        self.assertEqual(answer.await_count, 4)
        self.assertEqual(
            [call.args[0] for call in answer.await_args_list],
            ["Checking payment...", bot_module.build_order_status_text(
                db.tables["orders"][0], db.tables["payments"][0], "telegram"),
             "Checking payment...", bot_module.build_order_status_text(
                 db.tables["orders"][0], db.tables["payments"][0], "telegram")],
        )


if __name__ == "__main__":
    unittest.main()
