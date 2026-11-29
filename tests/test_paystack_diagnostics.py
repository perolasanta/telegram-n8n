"""Exact money, pre-request amount assertion and confirmation diagnostics."""

import asyncio
import os
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "test-service-key")

import bot
import main
import paystack_transfer as pt
import whatsapp


OBSERVED_TOTALS = (
    "100", "1000", "2400", "2450", "2480", "2490", "2500",
    "5400", "7700", "25000", "130000", "200000",
)
REF = "1f2d3c4b-0000-4000-8000-000000000001"
RESTAURANT = {
    "id": "restaurant-1", "paystack_enabled": True,
    "paystack_subaccount_code": "ACCT_x", "commission_percentage": "0",
    "whatsapp_phone_number_id": "phone-id", "whatsapp_access_token": "token",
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

    def insert(self, values):
        self.op = "insert"
        self.values = values
        return self

    def update(self, values):
        self.op = "update"
        self.values = values
        return self

    def eq(self, key, value):
        self.filters.append((key, value))
        return self

    def limit(self, _count):
        return self

    def _matches(self, row):
        return all(row.get(key) == value for key, value in self.filters)

    def execute(self):
        if self.table == "restaurants":
            return Result([dict(self.db.restaurant)])
        if self.op == "insert":
            row = dict(self.values)
            self.db.rows.append(row)
            return Result([row])
        if self.op == "update":
            updated = []
            for row in self.db.rows:
                if self._matches(row):
                    row.update(self.values)
                    updated.append(dict(row))
            if self.table == "orders" and "payment_status" in self.values:
                self.db.order_status = self.values["payment_status"]
            return Result(updated)
        if self.table == "orders":
            if self.fields == "payment_status":
                return Result([{"payment_status": self.db.order_status}])
            return Result([{
                "telegram_user_id": None,
                "customer_contact": "2348012345678",
                "order_channel": "whatsapp",
                "restaurant_id": "restaurant-1",
                "total_amount": "5400",
                "payment_method": "Paystack",
                "order_items": [{"quantity": 1, "menu_items": {"name": "Rice"}}],
                "restaurants": {
                    "kitchen_chat_id": -100123,
                    "manager_telegram_id": 42,
                    "whatsapp_phone_number_id": "phone-id",
                    "whatsapp_access_token": "token",
                },
            }])
        if self.table == "payments":
            return Result([dict(row) for row in self.db.rows if self._matches(row)])
        return Result()


class FakeDB:
    def __init__(self, restaurant=None, payment=None):
        self.restaurant = dict(restaurant or RESTAURANT)
        self.rows = [dict(payment)] if payment else []
        self.order_status = "pending"

    def table(self, name):
        return Query(self, name)


class FakeState:
    def __init__(self, db, **data):
        self.supabase = db
        self.data = dict(data)

    async def get_data(self):
        return self.data

    async def update_data(self, **kwargs):
        self.data.update(kwargs)

    async def set_state(self, _value):
        return None


class FakeResponse:
    status_code = 200

    def json(self):
        return {"status": True, "data": {"authorization_url": "https://checkout.example/x"}}


class FakeChargeResponse:
    status_code = 200

    def json(self):
        return {"status": True, "data": {
            "reference": "order-3", "status": "pending",
            "account_name": "Transfer Account", "account_number": "0123456789",
            "account_expires_at": "2099-01-01T00:30:00Z",
            "bank": {"name": "Test Bank"},
        }}


class RecordingClient:
    def __init__(self):
        self.posts = []
        self.gets = []

    async def post(self, url, headers=None, json=None, timeout=None):
        self.posts.append((url, dict(json or {})))
        return FakeChargeResponse() if url.endswith("/charge") else FakeResponse()

    async def get(self, url, headers=None, timeout=None):
        self.gets.append(url)
        return FakeResponse()


def callback_stub():
    return SimpleNamespace(
        from_user=SimpleNamespace(id=1, username=None, first_name="Customer"),
        message=SimpleNamespace(answer=AsyncMock()),
        answer=AsyncMock(),
    )


class WholeNairaMoneyTests(unittest.TestCase):
    def test_observed_double_fee_cases_round_up(self):
        self.assertEqual(pt.compute_paystack_charge(Decimal("5400"), "card").charged_amount, Decimal("5584"))
        self.assertEqual(pt.compute_paystack_charge(Decimal("2600"), "card").charged_amount, Decimal("2742"))
        self.assertEqual(pt.compute_paystack_charge(Decimal("5400"), "transfer").charged_amount, Decimal("5584"))
        self.assertEqual(pt.compute_paystack_charge(Decimal("2600"), "transfer").charged_amount, Decimal("2742"))

    def test_all_totals_both_channels(self):
        for channel in ("card", "transfer"):
            for value in OBSERVED_TOTALS:
                with self.subTest(channel=channel, total=value):
                    total = Decimal(value)
                    charge = pt.compute_paystack_charge(total, channel)
                    self.assertEqual(charge.charged_amount, charge.charged_amount.to_integral_value())
                    self.assertEqual(charge.charged_amount_kobo % 100, 0)
                    self.assertGreaterEqual(
                        charge.charged_amount - pt.paystack_fee(charge.charged_amount, channel), total
                    )
                    self.assertEqual(charge.subaccount_share, total)
                    self.assertEqual(charge.subaccount_share_kobo, int(total * 100))
                    self.assertEqual(charge.charged_amount - charge.transaction_charge, total)
                    self.assertGreaterEqual(charge.transaction_charge, pt.paystack_fee(charge.charged_amount, channel))


class PaystackRequestAmountTests(unittest.IsolatedAsyncioTestCase):
    async def _telegram_card(self, total="5400"):
        db = FakeDB()
        state = FakeState(db, restaurant_id="restaurant-1", total_price=total)
        callback = callback_stub()
        client = RecordingClient()
        with patch.object(bot, "supabase", db), \
             patch.object(bot, "PAYSTACK_SECRET_KEY", "test-secret"), \
             patch.object(bot.http_clients, "get_paystack_client", lambda: client), \
             patch.object(bot, "create_order_in_db", AsyncMock(return_value=("order-1", {}))), \
             patch.object(bot, "get_paystack_email_for_user", AsyncMock(return_value="a@example.ng")):
            await bot.payment_paystack(callback, state)
        return db, client

    async def _whatsapp_card(self, total="5400"):
        db = FakeDB()
        client = RecordingClient()
        state = FakeState(db, total_price=total, customer_name="Customer")
        with patch.object(bot, "PAYSTACK_SECRET_KEY", "test-secret"), \
             patch.object(bot.http_clients, "get_paystack_client", lambda: client), \
             patch.object(whatsapp, "create_order_in_db", AsyncMock(return_value=("order-2", {}))), \
             patch.object(whatsapp, "clear_keeping_table_binding", AsyncMock()), \
             patch.object(whatsapp, "send_text", AsyncMock()) as send:
            await whatsapp.start_paystack_payment(
                state, RESTAURANT, "2348012345678", "Customer", Decimal(total)
            )
        return db, client, send

    async def test_telegram_card_sends_exactly_the_stored_kobo(self):
        db, client = await self._telegram_card()
        charge = pt.compute_paystack_charge(Decimal("5400"), "card")
        self.assertEqual(len(client.posts), 1)
        self.assertEqual(client.posts[0][0], "https://api.paystack.co/transaction/initialize")
        self.assertEqual(client.posts[0][1]["amount"], charge.charged_amount_kobo)
        self.assertEqual(db.rows[0]["charged_amount"], str(charge.charged_amount))
        self.assertEqual(client.posts[0][1]["amount"], int(Decimal(db.rows[0]["charged_amount"]) * 100))

    async def test_whatsapp_card_sends_exactly_the_stored_kobo(self):
        db, client, _ = await self._whatsapp_card()
        charge = pt.compute_paystack_charge(Decimal("5400"), "card")
        self.assertEqual(len(client.posts), 1)
        self.assertEqual(client.posts[0][1]["amount"], charge.charged_amount_kobo)
        self.assertEqual(client.posts[0][1]["amount"], int(Decimal(db.rows[0]["charged_amount"]) * 100))

    async def test_transfer_flows_send_exactly_the_stored_kobo(self):
        for customer_channel in ("telegram", "whatsapp"):
            with self.subTest(channel=customer_channel):
                db = FakeDB()
                client = RecordingClient()
                order = {
                    "id": "order-3", "total_amount": "5400", "restaurant_id": "restaurant-1",
                    "order_channel": customer_channel,
                }
                charge = pt.compute_paystack_charge(Decimal("5400"), "transfer")
                db.rows.append({
                    "order_id": "order-3", "restaurant_id": "restaurant-1", "channel": "transfer",
                    "paystack_reference": "order-3", **pt.payment_amount_fields(charge),
                })
                with patch.object(os, "getenv", side_effect=lambda key, default=None: "test-secret" if key == "PAYSTACK_SECRET_KEY" else default), \
                     patch.object(pt.http_clients, "get_paystack_client", lambda: client):
                    details = await pt.create_transfer_charge(
                        order, RESTAURANT, "a@example.ng", db, charge=charge
                    )
                self.assertTrue(details)
                self.assertEqual(len(client.posts), 1)
                self.assertEqual(client.posts[0][1]["amount"], charge.charged_amount_kobo)
                self.assertEqual(client.posts[0][1]["amount"], int(Decimal(db.rows[-1]["charged_amount"]) * 100))

    async def test_assertion_blocks_deliberately_mismatched_card_call(self):
        db = FakeDB(payment={
            "order_id": "order-9", "restaurant_id": "restaurant-1", "channel": "card",
            "paystack_reference": "order-9", "charged_amount": "5583.76", "amount": "5583.76",
        })
        client = RecordingClient()
        charge = pt.compute_paystack_charge(Decimal("5400"), "card")
        with patch.object(bot, "PAYSTACK_SECRET_KEY", "test-secret"), \
             patch.object(bot.http_clients, "get_paystack_client", lambda: client), \
             self.assertRaises(pt.PaystackAmountMismatch):
            await bot.create_paystack_payment_link(
                "order-9", charge, "a@example.ng", "ACCT_x", db=db,
                restaurant_id="restaurant-1", channel="telegram",
            )
        self.assertEqual(client.posts, [])

    async def test_assertion_blocks_deliberately_mismatched_transfer_call(self):
        db = FakeDB()
        client = RecordingClient()
        order = {"id": "order-9", "total_amount": "5400", "restaurant_id": "restaurant-1", "order_channel": "telegram"}
        charge = pt.compute_paystack_charge(Decimal("5400"), "transfer")
        db.rows.append({
            "order_id": "order-9", "restaurant_id": "restaurant-1", "channel": "transfer",
            "paystack_reference": "order-9", "charged_amount": "2741.12", "amount": "2741.12",
        })
        with patch.object(os, "getenv", side_effect=lambda key, default=None: "test-secret" if key == "PAYSTACK_SECRET_KEY" else default), \
             patch.object(pt.http_clients, "get_paystack_client", lambda: client), \
             self.assertRaises(pt.PaystackAmountMismatch):
            await pt.create_transfer_charge(order, RESTAURANT, "a@example.ng", db, charge=charge)
        self.assertEqual(client.posts, [])


class PaystackConfirmationAmountTests(unittest.IsolatedAsyncioTestCase):
    async def _confirm(self, paid_kobo, stored="5584", fee="183.76", extra=None,
                       return_admin=False, clear_throttle=True):
        payment = {
            "charged_amount": stored, "amount": stored, "order_total": "5400",
            "fee": fee, "commission": "0", "status": "pending",
            "channel": "card", "restaurant_id": "restaurant-1",
            "paystack_reference": REF,
        }
        db = FakeDB(payment=payment)
        target_bot = SimpleNamespace(send_message=AsyncMock())
        admin_bot = SimpleNamespace(send_message=AsyncMock())
        data = {"reference": REF, "amount": paid_kobo, "currency": "NGN", "status": "success"}
        if extra:
            data.update(extra)
        if clear_throttle:
            main._fee_drift_alerted_at.clear()
        with patch.object(main, "supabase", db), \
             patch.object(main, "PAYSTACK_SECRET_KEY", "test-secret"), \
             patch.object(main, "get_bot_for_order", AsyncMock(return_value=target_bot)), \
             patch.object(main, "send_order_to_kitchen_from_db", AsyncMock()) as kitchen, \
             patch.object(main, "deduct_inventory_for_order", AsyncMock(return_value=[])), \
             patch.object(main, "send_restock_alert", AsyncMock()), \
             patch.object(main, "notify_order_customer", AsyncMock()) as notify, \
             patch.object(main, "send_order_receipt", AsyncMock()) as receipt, \
             patch.object(main, "bot", admin_bot), \
             patch.object(main, "ADMIN_TELEGRAM_ID", "999"), \
             patch.object(main.logger, "error") as log_error, \
             patch.object(main.logger, "warning") as log_warning:
            result = await main.confirm_paystack_payment(REF, "webhook", data)
            # Let the non-blocking owner alert task finish under the patches.
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        outcome = (result, db, target_bot, kitchen, notify, receipt, log_error, log_warning)
        return outcome + (admin_bot,) if return_admin else outcome

    async def test_exact_amount_confirms_with_one_kitchen_notification(self):
        result, db, target_bot, kitchen, notify, _, _, _ = await self._confirm(558400)
        self.assertEqual(result, {"status": "ok"})
        self.assertEqual(db.order_status, "confirmed")
        kitchen.assert_awaited_once()
        notify.assert_awaited_once()
        target_bot.send_message.assert_not_awaited()

    async def test_different_amount_alerts_once_and_does_not_confirm(self):
        result, db, target_bot, kitchen, _, _, _, _ = await self._confirm(577032)
        self.assertEqual(result, {"status": "needs_review"})
        self.assertEqual(db.order_status, "pending")
        kitchen.assert_not_awaited()
        target_bot.send_message.assert_awaited_once()
        alert = target_bot.send_message.await_args.args[1]
        self.assertIn("OVERPAID", alert)
        self.assertIn("₦5,770.32", alert)
        self.assertIn("₦5,584", alert)

    async def test_requested_amount_fee_note_is_added_without_changing_the_block(self):
        result, db, target_bot, kitchen, _, _, log_error, _ = await self._confirm(
            577032, extra={"requested_amount": 558400}
        )
        self.assertEqual(result, {"status": "needs_review"})
        self.assertEqual(db.order_status, "pending")
        kitchen.assert_not_awaited()
        target_bot.send_message.assert_awaited_once()
        alert = target_bot.send_message.await_args.args[1]
        self.assertIn(
            "Paystack added ₦186.32 on top of the requested amount. "
            "Check the Paystack dashboard fee settings.",
            alert,
        )
        self.assertTrue(any("Paystack added fee above requested amount" in str(call) for call in log_error.call_args_list))


class FeeDriftTests(unittest.IsolatedAsyncioTestCase):
    """Owner-only fee drift alerts never change confirmation or flood the owner."""

    async def _confirm(self, *args, **kwargs):
        return await PaystackConfirmationAmountTests._confirm(self, *args, **kwargs)

    async def test_equal_fees_alert_nothing(self):
        result, _, _, kitchen, _, _, _, log_warning, admin = await self._confirm(
            558400, extra={"fees": 18376}, return_admin=True
        )
        self.assertEqual(result, {"status": "ok"})
        kitchen.assert_awaited_once()
        admin.send_message.assert_not_awaited()
        log_warning.assert_not_called()

    async def test_missing_fee_field_is_skipped(self):
        _, _, _, _, _, _, _, _, admin = await self._confirm(
            558400, return_admin=True
        )
        admin.send_message.assert_not_awaited()

    async def test_difference_above_threshold_alerts_owner_once(self):
        _, _, _, _, _, _, _, log_warning, admin = await self._confirm(
            558400, extra={"fees": 20000}, return_admin=True
        )
        admin.send_message.assert_awaited_once()
        args = admin.send_message.await_args.args
        self.assertEqual(args[0], 999)
        message = args[1]
        self.assertIn("WhatsApp", message)
        self.assertIn("Card", message)
        self.assertIn(REF, message)
        self.assertIn("₦183.76", message)
        self.assertIn("₦200.00", message)
        self.assertIn(
            "Paystack fee differs from the configured rate. Check the Paystack pricing "
            "constants in the shared charge helper.",
            message,
        )
        self.assertTrue(any("fee differs from configured rate" in str(call) for call in log_warning.call_args_list))

    async def test_repeated_difference_within_24_hours_does_not_re_alert(self):
        await self._confirm(558400, extra={"fees": 20000}, return_admin=True)
        _, _, _, _, _, _, _, _, second_admin = await self._confirm(
            558400, extra={"fees": 20000}, return_admin=True, clear_throttle=False
        )
        second_admin.send_message.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
