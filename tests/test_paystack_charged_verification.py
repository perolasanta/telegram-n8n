"""Payment confirmation against the stored charged amount (webhook and status check)."""

import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "test-service-key")

import main


REF = "1f2d3c4b-0000-4000-8000-000000000001"
CHARGED_PAYMENT = {
    "charged_amount": "1015.23", "amount": "1015.23", "order_total": "1000.00",
    "fee": "15.23", "commission": "0.00", "status": "pending",
    "channel": "card", "restaurant_id": "restaurant-1",
}


class Result:
    def __init__(self, data=None):
        self.data = data or []


class Query:
    def __init__(self, db, table):
        self.db = db
        self.table = table
        self.op = "select"
        self.fields = ""
        self.filters = []
        self.values = {}

    def select(self, fields):
        self.fields = fields
        return self

    def eq(self, key, value):
        self.filters.append((key, value))
        return self

    def neq(self, key, value):
        self.filters.append((key, value))
        return self

    def update(self, values):
        self.op = "update"
        self.values = values
        return self

    def execute(self):
        if self.op == "update":
            if self.table == "payments":
                if ("status", "pending") in self.filters and self.db.payment.get("status") != "pending":
                    return Result()
                self.db.payment.update(self.values)
            elif self.table == "orders" and "payment_status" in self.values:
                self.db.order_status = self.values["payment_status"]
            return Result([{"order_id": "order-1"}])
        if self.table == "payments":
            return Result([dict(self.db.payment)])
        if self.table == "orders":
            if self.fields == "payment_status":
                return Result([{"payment_status": self.db.order_status}])
            if self.fields == "total_amount":
                return Result([{"total_amount": self.db.order_total}])
            return Result([{
                "telegram_user_id": None,
                "customer_contact": "2348012345678",
                "order_channel": "whatsapp",
                "restaurant_id": "restaurant-1",
                "total_amount": self.db.order_total,
                "payment_method": "Paystack",
                "order_items": [{"quantity": 1, "menu_items": {"name": "Rice"}}],
                "restaurants": {
                    "kitchen_chat_id": -100123,
                    "manager_telegram_id": 42,
                    "whatsapp_phone_number_id": "phone-id",
                    "whatsapp_access_token": "token",
                },
            }])
        return Result()


class FakeDB:
    def __init__(self, payment, order_total="1000.00"):
        self.payment = dict(payment)
        self.order_total = order_total
        self.order_status = "pending"

    def table(self, name):
        return Query(self, name)


class FakeVerifyClient:
    def __init__(self, data):
        self.data = data

    async def get(self, url, headers=None, timeout=None):
        return SimpleNamespace(json=lambda: {"status": True, "data": self.data})


class ChargedAmountVerificationTests(unittest.IsolatedAsyncioTestCase):
    async def _run(self, payment, received_kobo, source="webhook", currency="NGN"):
        db = FakeDB(payment)
        target_bot = SimpleNamespace(send_message=AsyncMock())
        data = {"reference": REF, "amount": received_kobo, "currency": currency, "status": "success"}
        with patch.object(main, "supabase", db), \
             patch.object(main, "PAYSTACK_SECRET_KEY", "test-secret"), \
             patch.object(main, "get_bot_for_order", AsyncMock(return_value=target_bot)), \
             patch.object(main, "send_order_to_kitchen_from_db", AsyncMock()) as kitchen, \
             patch.object(main, "deduct_inventory_for_order", AsyncMock(return_value=[])), \
             patch.object(main, "send_restock_alert", AsyncMock()), \
             patch.object(main, "notify_order_customer", AsyncMock()), \
             patch.object(main, "send_order_receipt", AsyncMock(return_value=True)), \
             patch.object(main, "http_clients", SimpleNamespace(get_paystack_client=lambda: FakeVerifyClient(data))), \
             patch.object(main.logger, "error") as log_error, \
             patch.object(main.logger, "warning") as log_warning:
            if source == "webhook":
                result = await main.confirm_paystack_payment(REF, "webhook", data)
            else:
                result = await main.confirm_paystack_payment(REF, "telegram_status")
        return result, db, target_bot, kitchen, log_error, log_warning

    async def test_charged_amount_confirms_without_alert_and_one_kitchen_notification(self):
        result, db, target_bot, kitchen, _, _ = await self._run(CHARGED_PAYMENT, 101523)
        self.assertEqual(result, {"status": "ok"})
        target_bot.send_message.assert_not_awaited()
        kitchen.assert_awaited_once()
        self.assertEqual(db.order_status, "confirmed")

    async def test_genuine_mismatch_alerts_once_and_does_not_confirm(self):
        for received in (100000, 105000):
            with self.subTest(received=received):
                result, db, target_bot, kitchen, _, _ = await self._run(CHARGED_PAYMENT, received)
                self.assertEqual(result, {"status": "needs_review"})
                target_bot.send_message.assert_awaited_once()
                kitchen.assert_not_awaited()
                self.assertEqual(db.order_status, "pending")
                self.assertEqual(db.payment["status"], "needs_review")
                # A repeated webhook does not alert a second time.
                again, _, repeated_bot, _, _, _ = await self._run(db.payment, received)
                self.assertEqual(again, {"status": "needs_review"})
                repeated_bot.send_message.assert_not_awaited()

    async def test_legacy_row_falls_back_to_order_total(self):
        legacy = {"amount": "1000.00", "status": "pending", "channel": "card", "restaurant_id": "restaurant-1"}
        result, db, target_bot, kitchen, _, _ = await self._run(legacy, 100000)
        self.assertEqual(result, {"status": "ok"})
        target_bot.send_message.assert_not_awaited()
        kitchen.assert_awaited_once()
        self.assertEqual(db.order_status, "confirmed")

    async def test_status_check_uses_charged_amount(self):
        result, db, target_bot, kitchen, _, _ = await self._run(
            CHARGED_PAYMENT, 101523, source="telegram_status"
        )
        self.assertEqual(result, {"status": "ok"})
        target_bot.send_message.assert_not_awaited()
        kitchen.assert_awaited_once()
        self.assertEqual(db.order_status, "confirmed")

    async def test_instant_transfer_flow_confirms_with_charged_amount(self):
        transfer = {**CHARGED_PAYMENT, "channel": "transfer", "charged_amount": "7918.79", "amount": "7918.79"}
        result, db, target_bot, kitchen, _, _ = await self._run(transfer, 791879)
        self.assertEqual(result, {"status": "ok"})
        target_bot.send_message.assert_not_awaited()
        kitchen.assert_awaited_once()
        self.assertEqual(db.order_status, "confirmed")

    async def test_no_secret_in_logs(self):
        _, _, _, _, log_error, log_warning = await self._run(CHARGED_PAYMENT, 100000)
        for call in list(log_error.call_args_list) + list(log_warning.call_args_list):
            self.assertNotIn("test-secret", str(call))

    async def test_refund_defaults_to_charged_amount(self):
        payment = {**CHARGED_PAYMENT, "status": "needs_review", "orders": {}}
        db = FakeDB(payment)
        target_bot = SimpleNamespace(send_message=AsyncMock())

        class RefundClient:
            async def post(self, *_args, **_kwargs):
                return SimpleNamespace(
                    status_code=200,
                    json=lambda: {"status": True, "data": {"reference": "refund-1"}},
                )

        with patch.object(main, "supabase", db), \
             patch.object(main, "get_bot_for_order", AsyncMock(return_value=target_bot)), \
             patch.object(main, "notify_order_customer", AsyncMock()) as notify, \
             patch.object(main, "http_clients", SimpleNamespace(get_paystack_client=lambda: RefundClient())):
            result = await main.refund_paystack_payment(REF)
        self.assertEqual(result, {"status": "ok"})
        self.assertIn("₦1,015", notify.await_args.args[-1])


if __name__ == "__main__":
    unittest.main()
