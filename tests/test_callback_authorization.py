"""Identity checks for order/payment callbacks on shared and delivery bots."""
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "test-service-key")

import bot as bot_module


ORDER_ID = "order-aaaaaaaa"
OTHER_ORDER_ID = "order-bbbbbbbb"
KITCHEN_A = -1001
KITCHEN_B = -2002
DISPATCH_A = -3003
MANAGER_A = 4242
CUSTOMER_A = 777


def tenant(restaurant_id, kitchen_chat_id, manager_telegram_id=None, dispatch_group_id=None):
    return {
        "id": restaurant_id,
        "kitchen_chat_id": kitchen_chat_id,
        "manager_telegram_id": manager_telegram_id,
        "dispatch_group_id": dispatch_group_id,
    }


RESTAURANT_A = tenant("restaurant-a", KITCHEN_A, MANAGER_A, DISPATCH_A)
RESTAURANT_B = tenant("restaurant-b", KITCHEN_B, 999, -4004)
MANAGERLESS = tenant("restaurant-c", KITCHEN_A, None, DISPATCH_A)


class FakeResult:
    def __init__(self, data):
        self.data = data


class FakeQuery:
    def __init__(self, database, table_name):
        self.database = database
        self.table_name = table_name
        self.filters = {}

    def select(self, *_args, **_kwargs):
        return self

    def eq(self, column, value):
        self.filters[column] = value
        return self

    def limit(self, *_args, **_kwargs):
        return self

    def execute(self):
        rows = self.database.tables.get(self.table_name, [])
        return FakeResult([
            dict(row) for row in rows
            if all(row.get(key) == value for key, value in self.filters.items())
        ])


class FakeDB:
    def __init__(self):
        self.tables = {
            "restaurants": [RESTAURANT_A, RESTAURANT_B, MANAGERLESS],
            "orders": [
                {
                    "id": ORDER_ID, "restaurant_id": "restaurant-a",
                    "telegram_user_id": CUSTOMER_A, "order_channel": "telegram",
                    "order_status": "pending", "restaurants": RESTAURANT_A,
                },
                {
                    "id": OTHER_ORDER_ID, "restaurant_id": "restaurant-b",
                    "telegram_user_id": CUSTOMER_A, "order_channel": "telegram",
                    "restaurants": RESTAURANT_B,
                },
            ],
            "payments": [{
                "order_id": ORDER_ID, "restaurant_id": "restaurant-a",
                "paystack_reference": "ref-123",
            }],
        }

    def table(self, name):
        return FakeQuery(self, name)


class FakeMessage:
    def __init__(self, chat_id):
        self.chat = SimpleNamespace(id=chat_id)
        self.message_id = 1
        self.text = None
        self.caption = None
        self.photo = None

    async def answer(self, *args, **kwargs):
        return None

    async def edit_reply_markup(self, **_kwargs):
        return None


class FakeCallback:
    def __init__(self, data, user_id, chat_id):
        self.data = data
        self.from_user = SimpleNamespace(id=user_id, username="tester")
        self.message = FakeMessage(chat_id)
        self.answer = AsyncMock()


def callback(prefix, user_id, chat_id):
    return FakeCallback(f"{prefix}{ORDER_ID}", user_id, chat_id)


class AuthorizeCallbackTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.database = FakeDB()

    async def call(self, cb, context, role):
        with patch.object(bot_module, "supabase", self.database):
            return await bot_module.authorize_callback(cb, context, role)

    async def test_kitchen_allows_kitchen_chat_or_manager(self):
        order = self.database.tables["orders"][0]
        allowed_chat = callback("preparing_", 1, KITCHEN_A)
        allowed_manager = callback("preparing_", MANAGER_A, 12345)
        self.assertTrue(await self.call(allowed_chat, order, "kitchen"))
        self.assertTrue(await self.call(allowed_manager, order, "kitchen"))
        allowed_chat.answer.assert_not_awaited()
        allowed_manager.answer.assert_not_awaited()

    async def test_kitchen_rejects_unrelated_chat_and_user(self):
        order = self.database.tables["orders"][0]
        cb = callback("preparing_", 1, 99999)
        with self.assertLogs(level="WARNING") as logs:
            self.assertFalse(await self.call(cb, order, "kitchen"))
        cb.answer.assert_awaited_once_with("Not authorised", show_alert=True)
        joined = " ".join(logs.output)
        for piece in ("preparing_", "user_id=1", "chat_id=99999"):
            self.assertIn(piece, joined)

    async def test_order_from_another_restaurant_is_rejected(self):
        # Kitchen A tries to use an id belonging to restaurant B: the tenant is
        # resolved from the order, so B's kitchen chat is the only one allowed.
        order_b = self.database.tables["orders"][1]
        wrong_chat = callback("preparing_", 1, KITCHEN_A)
        right_chat = FakeCallback(f"preparing_{OTHER_ORDER_ID}", 1, KITCHEN_B)
        with self.assertLogs(level="WARNING"):
            self.assertFalse(await self.call(wrong_chat, order_b, "kitchen"))
        self.assertTrue(await self.call(right_chat, order_b, "kitchen"))

    async def test_manager_money_actions_require_manager_identity(self):
        order = self.database.tables["orders"][0]
        manager = callback("psaccept_", MANAGER_A, 99999)
        kitchen_only = callback("psaccept_", 1, KITCHEN_A)
        self.assertTrue(await self.call(manager, order, "manager"))
        with self.assertLogs(level="WARNING"):
            self.assertFalse(await self.call(kitchen_only, order, "manager"))
        kitchen_only.answer.assert_awaited_once_with("Not authorised", show_alert=True)

    async def test_managerless_restaurant_falls_back_to_kitchen_chat_with_warning(self):
        order = {
            "id": ORDER_ID, "restaurant_id": "restaurant-c",
            "telegram_user_id": CUSTOMER_A, "restaurants": MANAGERLESS,
        }
        kitchen = callback("psmrefund_", 1, KITCHEN_A)
        with self.assertLogs(level="WARNING") as logs:
            self.assertTrue(await self.call(kitchen, order, "manager"))
        self.assertIn("manager-less", " ".join(logs.output).lower())
        kitchen.answer.assert_not_awaited()

        outsider = callback("psmrefund_", 1, 99999)
        with self.assertLogs(level="WARNING"):
            self.assertFalse(await self.call(outsider, order, "manager"))
        outsider.answer.assert_awaited_once_with("Not authorised", show_alert=True)

    async def test_rider_requires_dispatch_group_chat(self):
        order = self.database.tables["orders"][0]
        rider = callback("delivered_", 1, DISPATCH_A)
        kitchen = callback("delivered_", 1, KITCHEN_A)
        self.assertTrue(await self.call(rider, order, "rider"))
        with self.assertLogs(level="WARNING"):
            self.assertFalse(await self.call(kitchen, order, "rider"))
        kitchen.answer.assert_awaited_once_with("Not authorised", show_alert=True)

    async def test_customer_check_payment_rejects_another_user(self):
        order = self.database.tables["orders"][0]
        owner = callback("pcheck_", CUSTOMER_A, 123)
        other = callback("pcheck_", CUSTOMER_A + 1, 123)
        self.assertTrue(await self.call(owner, order, "customer"))
        with self.assertLogs(level="WARNING"):
            self.assertFalse(await self.call(other, order, "customer"))
        other.answer.assert_awaited_once_with("Not authorised", show_alert=True)

    async def test_unknown_role_is_denied(self):
        cb = callback("preparing_", MANAGER_A, KITCHEN_A)
        with self.assertLogs(level="WARNING"):
            self.assertFalse(await self.call(cb, self.database.tables["orders"][0], "unknown"))
        cb.answer.assert_awaited_once_with("Not authorised", show_alert=True)


class CallbackHandlerAuthorizationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.database = FakeDB()
        self.order = dict(self.database.tables["orders"][0])
        self.order.update({
            "order_status": "pending", "order_type": "dine_in",
            "payment_method": "Cash Payment", "payment_status": "confirmed",
        })

    async def test_preparing_does_nothing_when_not_authorized(self):
        cb = callback("preparing_", 1, 99999)
        with patch.object(bot_module, "supabase", self.database), \
             patch.object(bot_module, "fetch_kitchen_order", return_value=self.order), \
             patch.object(bot_module, "claim_order_status") as claim, \
             patch.object(bot_module, "refresh_kitchen_order_board", AsyncMock()) as refresh, \
             self.assertLogs(level="WARNING"):
            await bot_module.handle_preparing(cb, AsyncMock())
        claim.assert_not_called()
        refresh.assert_not_awaited()
        cb.answer.assert_awaited_once_with("Not authorised", show_alert=True)

    async def test_delivered_does_nothing_from_kitchen_chat(self):
        cb = callback("delivered_", 1, KITCHEN_A)
        with patch.object(bot_module, "supabase", self.database), self.assertLogs(level="WARNING"):
            await bot_module.rider_marked_delivered_handler(cb, AsyncMock())
        self.assertEqual(self.database.tables["orders"][0]["order_status"], "pending")
        cb.answer.assert_awaited_once_with("Not authorised", show_alert=True)

    async def test_check_payment_rejects_another_user_before_confirmation(self):
        cb = callback("pcheck_", CUSTOMER_A + 1, 123)
        with patch.object(bot_module, "supabase", self.database), \
             patch("main.confirm_paystack_payment", AsyncMock()) as confirm, \
             self.assertLogs(level="WARNING"):
            await bot_module.check_instant_transfer(cb)
        confirm.assert_not_awaited()
        # Check payment now acknowledges the tap first, then denies the action.
        self.assertEqual(cb.answer.await_count, 2)
        self.assertEqual(cb.answer.await_args.args, ("Not authorised",))
        self.assertEqual(cb.answer.await_args.kwargs, {"show_alert": True})

    async def test_accept_mismatch_rejects_non_manager_without_changing_state(self):
        cb = FakeCallback("psaccept_ref-123", 1, KITCHEN_A)
        with patch.object(bot_module, "_callback_payment_context",
                          AsyncMock(return_value=self.database.tables["orders"][0])), \
             patch("main.accept_paystack_mismatch", AsyncMock()) as accept, \
             self.assertLogs(level="WARNING"):
            await bot_module.accept_paystack_mismatch(cb)
        accept.assert_not_awaited()
        cb.answer.assert_awaited_once_with("Not authorised", show_alert=True)


if __name__ == "__main__":
    unittest.main()
