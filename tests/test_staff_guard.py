"""Pure staff-guard logic: command parsing, callback prefixes, staff ids."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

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


if __name__ == "__main__":
    unittest.main()
