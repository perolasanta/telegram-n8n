"""Late-payment and stock-conflict alerts, single-use buttons and channel routing."""
import os
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "test-service-key")

import bot as bot_module
import main as main_module
import whatsapp as whatsapp_module

REF = "1f2d3c4b-0000-4000-8000-000000000001"
MANAGER = 42
KITCHEN = -100123
PAYMENT = {
    "order_id": REF, "restaurant_id": "restaurant-1", "paystack_reference": REF,
    "charged_amount": "1000.00", "amount": "1000.00", "status": "pending",
    "channel": "card", "provider": "Paystack", "refund_reference": None,
}
ORDER = {
    "id": REF, "restaurant_id": "restaurant-1", "telegram_user_id": 7,
    "customer_name": "Ada", "customer_contact": "2348012345678",
    "order_channel": "telegram", "order_status": "pending", "payment_status": "pending",
    "total_amount": "1000.00", "payment_method": "Paystack", "manager_telegram_id": MANAGER,
    "restaurants": {
        "id": "restaurant-1", "kitchen_chat_id": KITCHEN, "manager_telegram_id": MANAGER,
        "whatsapp_phone_number_id": "phone-id", "whatsapp_access_token": "token",
    },
}
WEBHOOK = {"reference": REF, "amount": 100000, "currency": "NGN", "status": "success"}


class Result:
    def __init__(self, data=None):
        self.data = data or []


class Query:
    def __init__(self, db, table_name):
        self.db = db
        self.table_name = table_name
        self.filters = []
        self.values = None
        self.selected = None

    def select(self, fields):
        self.selected = fields
        return self

    def eq(self, key, value):
        self.filters.append(("eq", key, value))
        return self

    def neq(self, key, value):
        self.filters.append(("neq", key, value))
        return self

    def limit(self, *_args):
        return self

    def update(self, values):
        self.values = values
        return self

    @staticmethod
    def _matches(row, filters):
        for op, key, value in filters:
            actual = row.get(key)
            if op == "eq" and actual != value:
                return False
            if op == "neq" and actual == value:
                return False
        return True

    def execute(self):
        rows = self.db.tables.get(self.table_name, [])
        matched = [row for row in rows if self._matches(row, self.filters)]
        if self.values is not None:
            for row in matched:
                row.update(self.values)
            return Result([{key: row.get(key) for key in ("order_id", "id", "restaurant_id")} for row in matched])
        return Result([dict(row) for row in matched])


class FakeDB:
    def __init__(self, payment=None, order=None, order_items=None):
        self.tables = {
            "payments": [dict(payment or PAYMENT)],
            "orders": [dict(order or ORDER)],
            "order_items": [dict(item) for item in (order_items or [])],
        }

    def table(self, name):
        return Query(self, name)

    @property
    def payment(self):
        return self.tables["payments"][0]

    @property
    def order(self):
        return self.tables["orders"][0]


class FakeBot:
    def __init__(self):
        self.send_message = AsyncMock()
        self.edit_message_text = AsyncMock()


class FakePaystack:
    def __init__(self, fail=False):
        self.fail = fail
        self.posts = []

    async def post(self, url, headers=None, json=None, timeout=None):
        self.posts.append(dict(json or {}))
        if self.fail:
            return SimpleNamespace(status_code=400, json=lambda: {"status": False, "message": "declined"})
        return SimpleNamespace(status_code=200, json=lambda: {"status": True, "data": {"reference": "refund-1"}})


class FakeCallback:
    def __init__(self, data, user_id=MANAGER, chat_id=KITCHEN):
        self.data = data
        self.from_user = SimpleNamespace(id=user_id)
        self.message = SimpleNamespace(
            chat=SimpleNamespace(id=chat_id), message_id=1,
            text="Staff alert", caption=None, photo=None,
            edit_reply_markup=AsyncMock(),
        )
        self.answer = AsyncMock()


def confirm_patches(db, target_bot, kitchen, *, paystack=None, receipt=None):
    paystack = paystack or FakePaystack()
    return (
        patch.object(main_module, "supabase", db),
        patch.object(main_module, "PAYSTACK_SECRET_KEY", "test-secret"),
        patch.object(main_module, "get_bot_for_order", AsyncMock(return_value=target_bot)),
        patch.object(main_module, "send_order_to_kitchen_from_db", kitchen),
        patch.object(main_module, "deduct_inventory_for_order", AsyncMock(return_value=[])),
        patch.object(main_module, "send_restock_alert", AsyncMock()),
        patch.object(main_module, "notify_order_customer", AsyncMock()),
        patch.object(main_module, "send_order_receipt", receipt or AsyncMock()),
        patch.object(main_module, "refresh_kitchen_order_board", AsyncMock()),
        patch.object(main_module, "http_clients", SimpleNamespace(get_paystack_client=lambda: paystack)),
    )


async def run_with(patches, coro):
    started = [patcher.start() for patcher in patches]
    try:
        return await coro
    finally:
        for patcher in reversed(patches):
            patcher.stop()


class LatePaymentTests(unittest.IsolatedAsyncioTestCase):
    async def test_late_payment_alerts_once_and_never_sends_to_kitchen(self):
        db = FakeDB({**PAYMENT, "status": "expired"})
        target_bot, kitchen = FakeBot(), AsyncMock()
        patches = confirm_patches(db, target_bot, kitchen)
        result = await run_with(patches, main_module.confirm_paystack_payment(REF, "webhook", WEBHOOK))
        self.assertEqual(result, {"status": "late_payment"})
        self.assertEqual(db.payment["status"], "late_payment")
        kitchen.assert_not_awaited()
        target_bot.send_message.assert_awaited_once()
        args, kwargs = target_bot.send_message.await_args
        self.assertEqual(args[0], MANAGER)
        self.assertIn("Late payment", args[1])
        self.assertIn("₦1,000.00", args[1])
        self.assertIn("Ada", args[1])
        callbacks = [button.callback_data for row in kwargs["reply_markup"].inline_keyboard for button in row]
        self.assertIn(f"pslaterefund_{REF}", callbacks)
        self.assertIn(f"pslatedismiss_{REF}", callbacks)

        with patch.object(main_module, "supabase", db), \
             patch.object(main_module, "get_bot_for_order", AsyncMock(return_value=target_bot)), \
             patch.object(main_module, "send_order_to_kitchen_from_db", AsyncMock()) as second_kitchen:
            again = await main_module.confirm_paystack_payment(REF, "webhook", WEBHOOK)
        self.assertEqual(again, {"status": "late_payment"})
        self.assertEqual(target_bot.send_message.await_count, 1)
        second_kitchen.assert_not_awaited()

    async def test_refund_then_repeat_tap_calls_helper_once(self):
        db = FakeDB({**PAYMENT, "status": "late_payment", "refund_reference": "late_payment"})
        paystack = FakePaystack()
        callback = FakeCallback(f"pslaterefund_{REF}")
        with patch.object(bot_module, "supabase", db), \
             patch.object(main_module, "supabase", db), \
             patch.object(main_module, "http_clients", SimpleNamespace(get_paystack_client=lambda: paystack)), \
             patch.object(main_module, "PAYSTACK_SECRET_KEY", "test-secret"), \
             patch.object(main_module, "get_bot_for_order", AsyncMock(return_value=FakeBot())), \
             patch.object(main_module, "notify_order_customer", AsyncMock()) as notify:
            await bot_module.refund_late_payment_alert(callback)
            first_status = db.payment["status"]
            await bot_module.refund_late_payment_alert(callback)
        self.assertEqual(first_status, "refunded")
        self.assertEqual(len(paystack.posts), 1)
        self.assertIn("refund", notify.await_args.args[2].lower())
        self.assertIn("few business days", notify.await_args.args[2])
        self.assertIn("after your order expired", notify.await_args.args[2])
        callback.message.edit_reply_markup.assert_awaited()
        self.assertEqual(callback.answer.await_count, 2)

    async def test_dismiss_only_changes_review_status(self):
        db = FakeDB({**PAYMENT, "status": "late_payment", "refund_reference": "late_payment"})
        callback = FakeCallback(f"pslatedismiss_{REF}")
        with patch.object(bot_module, "supabase", db), \
             patch.object(main_module, "refund_paystack_payment", AsyncMock()) as refund:
            await bot_module.dismiss_late_payment_alert(callback)
        self.assertEqual(db.payment["status"], "reviewed")
        refund.assert_not_awaited()
        callback.message.edit_reply_markup.assert_awaited_once_with(reply_markup=None)
        callback.answer.assert_awaited_once_with("Marked reviewed.")

    async def test_refund_failure_releases_claim_and_points_to_dashboard(self):
        db = FakeDB({**PAYMENT, "status": "late_payment", "refund_reference": "late_payment"})
        callback = FakeCallback(f"pslaterefund_{REF}")
        with patch.object(bot_module, "supabase", db), \
             patch.object(main_module, "supabase", db), \
             patch.object(main_module, "http_clients", SimpleNamespace(
                 get_paystack_client=lambda: FakePaystack(fail=True))), \
             patch.object(main_module, "PAYSTACK_SECRET_KEY", "test-secret"), \
             patch.object(main_module, "get_bot_for_order", AsyncMock(return_value=FakeBot())), \
             patch.object(main_module, "notify_order_customer", AsyncMock()) as notify:
            await bot_module.refund_late_payment_alert(callback)
        self.assertEqual(db.payment["status"], "late_payment")
        notify.assert_not_awaited()
        self.assertIn("Paystack dashboard", callback.answer.await_args.args[0])

    async def test_non_manager_cannot_press_late_money_buttons(self):
        db = FakeDB({**PAYMENT, "status": "late_payment"})
        outsider = FakeCallback(f"pslaterefund_{REF}", user_id=999)
        with patch.object(bot_module, "supabase", db), \
             patch.object(main_module, "refund_paystack_payment", AsyncMock()) as refund:
            await bot_module.refund_late_payment_alert(outsider)
        refund.assert_not_awaited()
        outsider.message.edit_reply_markup.assert_not_awaited()
        outsider.answer.assert_awaited_once_with("Not authorised", show_alert=True)


class StockConflictTests(unittest.IsolatedAsyncioTestCase):
    def _shortage_db(self):
        return FakeDB(order_items=[{
            "order_id": REF, "restaurant_id": "restaurant-1", "menu_item_id": "item-1", "quantity": 3,
            "menu_items": {"name": "Rice", "inventory_count": 1,
                           "track_inventory": True, "is_available": True},
        }])

    async def test_conflict_alerts_once_and_skips_normal_kitchen_flow(self):
        db = self._shortage_db()
        target_bot, kitchen = FakeBot(), AsyncMock()
        notify = AsyncMock()
        patches = confirm_patches(db, target_bot, kitchen)
        patches = patches[:6] + (patch.object(main_module, "notify_order_customer", notify),) + patches[7:]
        result = await run_with(patches, main_module.confirm_paystack_payment(REF, "webhook", WEBHOOK))
        self.assertEqual(result, {"status": "stock_conflict"})
        self.assertEqual(db.payment["status"], "needs_review")
        self.assertEqual(db.payment["refund_reference"], "stock_conflict")
        kitchen.assert_not_awaited()
        target_bot.send_message.assert_awaited_once()
        args, kwargs = target_bot.send_message.await_args
        self.assertEqual(args[0], KITCHEN)
        self.assertIn("Stock conflict", args[1])
        self.assertIn("Rice", args[1])
        callbacks = [button.callback_data for row in kwargs["reply_markup"].inline_keyboard for button in row]
        self.assertIn(f"psfulfil_{REF}", callbacks)
        self.assertIn(f"psfullrefund_{REF}", callbacks)
        notify.assert_awaited_once()
        self.assertIn("just ran out", notify.await_args.args[2])
        self.assertEqual(target_bot.send_message.await_count, 1)
        with patch.object(main_module, "supabase", db):
            again = await main_module.confirm_paystack_payment(REF, "webhook", WEBHOOK)
        self.assertEqual(again, {"status": "already processed"})
        self.assertEqual(target_bot.send_message.await_count, 1)

    async def test_fulfil_anyway_runs_post_confirmation_once(self):
        db = FakeDB({**PAYMENT, "status": "needs_review", "refund_reference": "stock_conflict"},
                    {**ORDER, "payment_status": "confirmed"})
        callback = FakeCallback(f"psfulfil_{REF}", chat_id=KITCHEN)
        with patch.object(bot_module, "supabase", db), \
             patch.object(main_module, "run_post_confirmation_flow", AsyncMock()) as flow:
            await bot_module.fulfil_stock_conflict(callback)
            await bot_module.fulfil_stock_conflict(callback)
        flow.assert_awaited_once_with(REF)
        self.assertEqual(db.payment["status"], "confirmed")
        callback.message.edit_reply_markup.assert_awaited()

    async def test_user_outside_kitchen_cannot_fulfil(self):
        db = FakeDB({**PAYMENT, "status": "needs_review", "refund_reference": "stock_conflict"})
        callback = FakeCallback(f"psfulfil_{REF}", user_id=999, chat_id=999)
        with patch.object(bot_module, "supabase", db), \
             patch.object(main_module, "run_post_confirmation_flow", AsyncMock()) as flow:
            await bot_module.fulfil_stock_conflict(callback)
        flow.assert_not_awaited()
        callback.message.edit_reply_markup.assert_not_awaited()
        callback.answer.assert_awaited_once_with("Not authorised", show_alert=True)

    async def test_full_refund_cancels_once_and_uses_channel_wording(self):
        whatsapp_order = {**ORDER, "order_channel": "whatsapp", "telegram_user_id": None,
                          "payment_status": "confirmed"}
        db = FakeDB({**PAYMENT, "status": "needs_review", "refund_reference": "stock_conflict"},
                    whatsapp_order)
        callback = FakeCallback(f"psfullrefund_{REF}")
        paystack = FakePaystack()
        with patch.object(bot_module, "supabase", db), \
             patch.object(main_module, "supabase", db), \
             patch.object(main_module, "http_clients", SimpleNamespace(get_paystack_client=lambda: paystack)), \
             patch.object(main_module, "PAYSTACK_SECRET_KEY", "test-secret"), \
             patch.object(main_module, "get_bot_for_order", AsyncMock(return_value=FakeBot())), \
             patch.object(main_module, "notify_order_customer", AsyncMock()) as notify, \
             patch.object(bot_module, "cancel_pending_order", AsyncMock(return_value={"result": "cancelled"})) as cancel:
            await bot_module.full_refund_stock_conflict(callback)
            await bot_module.full_refund_stock_conflict(callback)
        self.assertEqual(len(paystack.posts), 1)
        notice = notify.await_args.args[2]
        self.assertIn("ran out", notice)
        self.assertIn("Reply MENU", notice)
        self.assertIn("few business days", notice)
        cancel.assert_awaited_once()
        self.assertTrue(cancel.await_args.kwargs["allow_confirmed_online"])
        self.assertEqual(cancel.await_args.kwargs["customer_contact"], whatsapp_order["customer_contact"])
        callback.message.edit_reply_markup.assert_awaited()

    async def test_non_manager_cannot_press_full_refund(self):
        db = FakeDB({**PAYMENT, "status": "needs_review", "refund_reference": "stock_conflict"})
        callback = FakeCallback(f"psfullrefund_{REF}", user_id=999)
        with patch.object(bot_module, "supabase", db), \
             patch.object(main_module, "refund_paystack_payment", AsyncMock()) as refund:
            await bot_module.full_refund_stock_conflict(callback)
        refund.assert_not_awaited()
        callback.answer.assert_awaited_once_with("Not authorised", show_alert=True)


class StrictQuery(Query):
    """Query builder that rejects columns absent from the order_items fixture schema."""

    ORDER_ITEM_COLUMNS = {
        "id", "order_id", "menu_item_id", "quantity", "unit_price", "subtotal", "menu_items",
    }

    def _check(self, column):
        if self.table_name == "order_items" and column not in self.ORDER_ITEM_COLUMNS:
            raise RuntimeError(f"column order_items.{column} does not exist")

    def select(self, fields):
        for part in fields.split(","):
            self._check(part.strip().split("(")[0])
        return super().select(fields)

    def eq(self, key, value):
        self._check(key)
        return super().eq(key, value)


class StrictDB(FakeDB):
    def table(self, name):
        return StrictQuery(self, name)


class PostConfirmationIsolationTests(unittest.IsolatedAsyncioTestCase):
    def _shortage_free_db(self):
        return StrictDB(order_items=[{
            "order_id": REF, "menu_item_id": "item-1", "quantity": 1,
            "menu_items": {"name": "Rice", "inventory_count": 5,
                           "track_inventory": True, "is_available": True},
        }])

    async def test_strict_schema_confirmation_sends_one_kitchen_notification(self):
        db = self._shortage_free_db()
        target_bot, kitchen = FakeBot(), AsyncMock()
        patches = confirm_patches(db, target_bot, kitchen)
        result = await run_with(patches, main_module.confirm_paystack_payment(REF, "webhook", WEBHOOK))
        self.assertEqual(result, {"status": "ok"})
        kitchen.assert_awaited_once()

    async def test_stock_check_failure_still_notifies_kitchen_and_logs_error(self):
        db = self._shortage_free_db()
        target_bot, kitchen = FakeBot(), AsyncMock()
        patches = confirm_patches(db, target_bot, kitchen)
        [patcher.start() for patcher in patches]
        try:
            with patch.object(main_module, "_find_stock_conflicts",
                              AsyncMock(side_effect=RuntimeError("stock failed"))), \
                 patch.object(main_module.logger, "error") as errors:
                result = await main_module.confirm_paystack_payment(REF, "webhook", WEBHOOK)
        finally:
            for patcher in reversed(patches):
                patcher.stop()
        self.assertEqual(result, {"status": "ok"})
        kitchen.assert_awaited_once()
        joined = " ".join(str(call) for call in errors.call_args_list)
        self.assertIn("stock_check", joined)
        self.assertIn(REF, joined)

    async def test_receipt_failure_does_not_prevent_kitchen_notification(self):
        db = self._shortage_free_db()
        target_bot = FakeBot()
        events = []

        async def kitchen_step(*_args, **_kwargs):
            events.append("kitchen")

        async def receipt_step(*_args, **_kwargs):
            events.append("receipt")
            raise RuntimeError("receipt failed")

        kitchen = AsyncMock(side_effect=kitchen_step)
        patches = confirm_patches(
            db, target_bot, kitchen,
            receipt=AsyncMock(side_effect=receipt_step),
        )
        with patch.object(main_module.logger, "error") as errors:
            result = await run_with(patches, main_module.confirm_paystack_payment(REF, "webhook", WEBHOOK))
        self.assertEqual(result, {"status": "ok"})
        kitchen.assert_awaited_once()
        self.assertEqual(events, ["kitchen", "receipt"])
        joined = " ".join(str(call) for call in errors.call_args_list)
        self.assertIn("receipt", joined)
        self.assertIn(REF, joined)


class CustomerRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def test_customer_notice_uses_originating_bot_and_channel(self):
        telegram_bot = FakeBot()
        await bot_module.notify_order_customer(telegram_bot, ORDER, "hello")
        telegram_bot.send_message.assert_awaited_once_with(ORDER["telegram_user_id"], "hello", parse_mode="HTML")

        whatsapp_order = {**ORDER, "order_channel": "whatsapp"}
        with patch.object(whatsapp_module, "send_text", AsyncMock()) as send:
            await bot_module.notify_order_customer(FakeBot(), whatsapp_order, "hello")
        send.assert_awaited_once_with("phone-id", "token", ORDER["customer_contact"], "hello\n\nReply MENU for options.")


if __name__ == "__main__":
    unittest.main()
