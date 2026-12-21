"""Pure staff-guard logic: command parsing, callback prefixes, staff ids."""
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.types import CallbackQuery, Chat, Message, User

import staff_guard


class StaffCommandTests(unittest.TestCase):
    def test_commands_with_and_without_botname(self):
        for text in ("/pending", "/pending@ChowlinBot", "/PENDING@chowlin_bot extra"):
            self.assertEqual(staff_guard.parse_command(text), "pending")
            self.assertTrue(staff_guard.is_staff_command(text))
        self.assertTrue(staff_guard.is_staff_command("/set_manager@ChowlinBot 1 2"))

    def test_all_real_staff_commands_are_allowed(self):
        for command in (
            "pending", "board", "menu", "restock", "daily_report",
            "weekly_report", "monthly_report", "register_manager",
            "set_manager", "activate", "set_delivery_fee", "add_zone",
            "order", "set_pod", "set_branding", "set_whatsapp_addon",
        ):
            self.assertTrue(staff_guard.is_staff_command("/" + command), command)

    def test_customer_commands_and_plain_text_are_not_staff(self):
        for text in ("/start", "/status", "/cancel", "/history",
                     "/cancel_order", "pending", "", None, "hello /pending"):
            self.assertFalse(staff_guard.is_staff_command(text), text)


class StaffCallbackTests(unittest.TestCase):
    def test_kitchen_dispatch_manager_prefixes(self):
        for data in (
            "confirm_pay_123", "reject_pay_123", "preparing_123", "ready_123",
            "dispatch_123", "delivered_123", "orderpick_123",
            "psaccept_ref", "psmrefund_ref_100", "psrefund_ref",
            "pslaterefund_ref", "pslatedismiss_ref", "psfulfil_ref",
            "psfullrefund_ref",
        ):
            self.assertTrue(staff_guard.is_staff_callback(data), data)

    def test_menu_and_restock_prefixes(self):
        for data in (
            "rsi_abc123", "kmc_abc123", "kmt_abc_def", "kmadm_abc_def",
            "kmb_abc123", "toggle_mod_opt:opt:item:cat", "noop",
        ):
            self.assertTrue(staff_guard.is_staff_callback(data), data)

    def test_customer_callbacks_are_not_staff(self):
        for data in (
            "order_type_delivery", "address_confirmed", "main_menu", "cat_1",
            "item_1", "qty_1_2", "custom_1", "view_cart", "clear_cart",
            "confirm_order", "zone_1", "mod_pick:1", "modqty_2", "tcn",
            "tcx_1", "tcy_1", "reorder_1", "pcheck_1", "pay_cash",
            "pay_paystack", "pay_transfer", "cadd", "crepeat_same", None, "",
        ):
            self.assertFalse(staff_guard.is_staff_callback(data), data)


class FakeQuery:
    def __init__(self, database, rows):
        self.database = database
        self.rows = rows

    def select(self, *_args):
        return self

    def execute(self):
        if self.database.error:
            raise RuntimeError("supabase unavailable")
        return SimpleNamespace(data=self.rows)


class FakeSupabase:
    def __init__(self, rows, error=False):
        self.rows = rows
        self.error = error

    def table(self, _name):
        return FakeQuery(self, self.rows)


class StaffIdTests(unittest.IsolatedAsyncioTestCase):
    async def test_is_staff_with_mocked_id_set(self):
        ids = frozenset({"100", "200", "-300"})
        with patch.object(
            staff_guard._staff_cache, "ids", new=AsyncMock(return_value=ids)
        ):
            self.assertTrue(await staff_guard.is_staff(object(), chat_id=-300))
            self.assertTrue(await staff_guard.is_staff(object(), user_id=200))
            self.assertTrue(await staff_guard.is_staff(object(), chat_id=100, user_id=999))
            self.assertFalse(await staff_guard.is_staff(object(), user_id=999))
            self.assertFalse(await staff_guard.is_staff(object(), chat_id=None, user_id=None))

    async def test_cache_collects_all_three_columns_and_keeps_stale_on_error(self):
        cache = staff_guard._StaffIdCache(ttl=60)
        fake = FakeSupabase([{
            "kitchen_chat_id": -100,
            "manager_telegram_id": 7,
            "dispatch_group_id": -200,
        }])
        expected = frozenset({"-100", "7", "-200"})
        self.assertEqual(await cache.ids(fake), expected)
        # Force a refresh while Supabase is failing: the stale set survives.
        cache._expires_at = 0.0
        fake.error = True
        self.assertEqual(await cache.ids(fake), expected)


class StaffIdFalsePositiveTests(unittest.IsolatedAsyncioTestCase):
    """A normal private-chat customer must never be classified as staff."""

    async def test_null_empty_and_zero_ids_are_ignored(self):
        cache = staff_guard._StaffIdCache(ttl=60)
        fake = FakeSupabase([{
            "kitchen_chat_id": None,
            "manager_telegram_id": "",
            "dispatch_group_id": "   ",
        }, {
            "kitchen_chat_id": 0,
            "manager_telegram_id": "0",
            "dispatch_group_id": "00",
        }])
        self.assertEqual(await cache.ids(fake), frozenset())

        # Even a zero-valued event id cannot match an empty staff set.
        self.assertFalse(staff_guard._id_matches(0, frozenset({"0"})))
        self.assertFalse(staff_guard._id_matches(" 0 ", frozenset({"0"})))
        self.assertFalse(staff_guard._id_matches(None, frozenset({"0"})))
        self.assertFalse(staff_guard._id_matches("", frozenset({"0"})))

    async def test_string_ids_with_whitespace_are_normalized(self):
        cache = staff_guard._StaffIdCache(ttl=60)
        fake = FakeSupabase([{
            "kitchen_chat_id": " 555 ",
            "manager_telegram_id": 777,
            "dispatch_group_id": "\t888\n",
        }])
        ids = await cache.ids(fake)
        self.assertEqual(ids, frozenset({"555", "777", "888"}))
        # Both int and padded-string event ids resolve to the same staff id.
        self.assertTrue(staff_guard._id_matches(555, ids))
        self.assertTrue(staff_guard._id_matches(" 555 ", ids))
        self.assertTrue(staff_guard._id_matches(888, ids))
        # Whitespace-only values are not ids at all.
        self.assertFalse(staff_guard._id_matches("   ", ids))
        with patch.object(
            staff_guard._staff_cache, "ids", new=AsyncMock(return_value=ids)
        ):
            self.assertTrue(await staff_guard.is_staff(fake, user_id=555))
            self.assertFalse(await staff_guard.is_staff(fake, user_id="   "))

    async def test_private_chat_user_id_equals_chat_id_reason(self):
        guard = staff_guard.StaffGuardMiddleware(object())
        event = SimpleNamespace(from_user=SimpleNamespace(id=42))
        chat = SimpleNamespace(id=42, type="private")

        # In a private chat chat.id == from_user.id. A matching id is the
        # staff *user*, not a staff chat id, and a non-match is a customer.
        with patch.object(staff_guard.StaffGuardMiddleware, "_chat", return_value=chat), \
             patch.object(staff_guard._staff_cache, "ids", new=AsyncMock(return_value=frozenset({"42"}))):
            self.assertEqual(await guard._staff_context(event, {}), (True, "staff_user"))
        with patch.object(staff_guard.StaffGuardMiddleware, "_chat", return_value=chat), \
             patch.object(staff_guard._staff_cache, "ids", new=AsyncMock(return_value=frozenset())):
            self.assertEqual(await guard._staff_context(event, {}), (False, ""))

        # Only chat.id matches -> staff_chat_id (e.g. a staff chat, not the user).
        event = SimpleNamespace(from_user=SimpleNamespace(id=99))
        with patch.object(staff_guard.StaffGuardMiddleware, "_chat", return_value=chat), \
             patch.object(staff_guard._staff_cache, "ids", new=AsyncMock(return_value=frozenset({"42"}))):
            self.assertEqual(await guard._staff_context(event, {}), (True, "staff_chat_id"))

    async def test_normal_private_customer_with_blank_ids_is_not_staff(self):
        guard = staff_guard.StaffGuardMiddleware(object())
        chat = SimpleNamespace(id=0, type="private")
        event = SimpleNamespace(from_user=SimpleNamespace(id=0))
        with patch.object(staff_guard.StaffGuardMiddleware, "_chat", return_value=chat), \
             patch.object(staff_guard._staff_cache, "ids",
                          new=AsyncMock(return_value=frozenset({"0", ""}))):
            self.assertEqual(await guard._staff_context(event, {}), (False, ""))


class StaffGuardLoggingTests(unittest.IsolatedAsyncioTestCase):
    """The drop line is diagnosable and never contains the message body."""

    @staticmethod
    def _message(chat_type="group", chat_id=-100, user_id=123, text="hello SECRET BODY"):
        return Message(
            message_id=1,
            date=datetime.now(timezone.utc),
            chat=Chat(id=chat_id, type=chat_type),
            from_user=User(id=user_id, is_bot=False, first_name="U"),
            text=text,
        )

    async def test_group_chat_message_drop_log(self):
        guard = staff_guard.StaffGuardMiddleware(object())
        handler = AsyncMock()
        with patch.object(
            staff_guard._staff_cache, "ids", new=AsyncMock(return_value=frozenset())
        ), self.assertLogs(level="INFO") as logs:
            self.assertIsNone(await guard(handler, self._message(), {}))
        handler.assert_not_awaited()
        line = " ".join(logs.output)
        self.assertIn("STAFF_GUARD drop kind=message", line)
        self.assertIn("chat_id=-100", line)
        self.assertIn("chat_type=group", line)
        self.assertIn("user_id=123", line)
        self.assertIn("reason=group_chat", line)
        self.assertIn("data=", line)
        self.assertNotIn("SECRET", line)

    async def test_disallowed_command_drop_log_uses_command_name_only(self):
        guard = staff_guard.StaffGuardMiddleware(object())
        with patch.object(
            staff_guard._staff_cache, "ids", new=AsyncMock(return_value=frozenset())
        ), self.assertLogs(level="INFO") as logs:
            await guard(AsyncMock(), self._message(text="/start SECRET BODY"), {})
        line = " ".join(logs.output)
        self.assertIn("reason=not_allowed_command", line)
        self.assertIn("data=start", line)
        self.assertNotIn("SECRET", line)

    async def test_callback_drop_log_truncates_data(self):
        guard = staff_guard.StaffGuardMiddleware(object())
        message = self._message()
        callback = CallbackQuery(
            id="1",
            from_user=message.from_user,
            chat_instance="ci",
            data="pcheck_" + "x" * 50,
            message=message,
        )
        with patch.object(
            staff_guard._staff_cache, "ids", new=AsyncMock(return_value=frozenset())
        ), patch.object(guard, "_answer_quietly", new=AsyncMock()), \
             self.assertLogs(level="INFO") as logs:
            await guard(AsyncMock(), callback, {})
        line = " ".join(logs.output)
        self.assertIn("STAFF_GUARD drop kind=callback", line)
        self.assertIn("reason=not_allowed_callback", line)
        self.assertIn("data=pcheck_" + "x" * 33, line)  # 40 chars total
        self.assertNotIn("x" * 34, line)

    async def test_refresh_log_reports_count_only(self):
        cache = staff_guard._StaffIdCache(ttl=60)
        fake = FakeSupabase([{
            "kitchen_chat_id": -1,
            "manager_telegram_id": 2,
            "dispatch_group_id": -3,
        }])
        with self.assertLogs(level="DEBUG") as logs:
            await cache.ids(fake)
        self.assertEqual(len(logs.output), 1)
        self.assertTrue(logs.output[0].endswith("STAFF_GUARD refreshed count=3"))


if __name__ == "__main__":
    unittest.main()
