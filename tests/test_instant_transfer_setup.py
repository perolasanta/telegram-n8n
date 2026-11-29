"""Focused transfer setup failure and success coverage."""
import os
import unittest
from unittest.mock import AsyncMock, patch

os.environ.setdefault("TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "test-service-key")

import whatsapp
from paystack_transfer import PaystackAmountMismatch


DETAILS = {
    "reference": "order-ref-1", "account_number": "0123456789",
    "account_name": "Transfer Account", "bank_name": "Test Bank",
    "expires_at": "2099-01-01T00:30:00Z",
}


class Result:
    def __init__(self, data=None):
        self.data = data or []


class Query:
    def __init__(self, db, table):
        self.db = db
        self.table = table
        self.op = None

    def insert(self, values):
        self.op = "insert"
        self.db.inserts.append(values)
        return self

    def update(self, values):
        self.op = "update"
        self.db.updates.append(values)
        return self

    def select(self, fields):
        return self

    def eq(self, *_args):
        return self

    def limit(self, _count):
        return self

    def execute(self):
        if self.op == "insert" and self.db.fail_insert:
            raise RuntimeError("database unavailable")
        if self.op == "update" and self.db.fail_update:
            raise RuntimeError("database unavailable")
        return Result()


class FakeDB:
    def __init__(self, fail_insert=False, fail_update=False):
        self.fail_insert = fail_insert
        self.fail_update = fail_update
        self.inserts = []
        self.updates = []

    def table(self, name):
        assert name == "payments"
        return Query(self, name)


class FakeState:
    def __init__(self, db):
        self.supabase = db
        self.data = {"total_price": "125.50"}
        self.states = []

    async def update_data(self, **kwargs):
        self.data.update(kwargs)

    async def get_data(self):
        return self.data

    async def set_state(self, value):
        self.states.append(value)


class InstantTransferSetupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.restaurant = {
            "id": "restaurant-1", "paystack_subaccount_code": "ACCT_1",
            "whatsapp_phone_number_id": "phone-id", "whatsapp_access_token": "token",
        }

    async def _run(self, db, charge_result):
        state = FakeState(db)
        order = {"id": "order-1", "total_amount": "125.50"}
        with patch.object(whatsapp, "create_order_in_db", AsyncMock(return_value=("order-1", order))), \
             patch.object(whatsapp, "create_transfer_charge", AsyncMock(return_value=charge_result)) as charge, \
             patch.object(whatsapp, "cancel_pending_order", AsyncMock()) as cancel, \
             patch.object(whatsapp, "send_text", AsyncMock()) as send:
            await whatsapp.start_instant_transfer(state, self.restaurant, "2348012345678", "Customer")
        return state, cancel, send, charge

    async def test_persist_failure_cancels_and_sends_setup_message(self):
        _, cancel, send, _ = await self._run(FakeDB(fail_insert=True), DETAILS)
        cancel.assert_awaited_once()
        text = send.await_args.args[-1]
        self.assertIn("Something went wrong while setting up your transfer", text)
        self.assertNotIn("isn't available right now", text)

    async def test_charge_failure_sends_unavailable_message(self):
        _, cancel, send, _ = await self._run(FakeDB(), None)
        cancel.assert_awaited_once()
        self.assertIn("Instant transfer isn't available right now", send.await_args.args[-1])

    async def test_success_persists_payment_and_sends_account_details(self):
        db = FakeDB()
        _, cancel, send, _ = await self._run(db, DETAILS)
        cancel.assert_not_awaited()
        self.assertEqual(db.inserts[0]["restaurant_id"], "restaurant-1")
        self.assertEqual(db.inserts[0]["paystack_reference"], "order-1")
        self.assertEqual(db.updates[0]["account_number"], DETAILS["account_number"])
        self.assertIn(DETAILS["account_number"], send.await_args.args[-1])

    async def test_amount_mismatch_never_calls_charge_and_cancels(self):
        db = FakeDB()
        state = FakeState(db)
        order = {"id": "order-1", "total_amount": "125.50"}
        with patch.object(whatsapp, "create_order_in_db", AsyncMock(return_value=("order-1", order))), \
             patch.object(whatsapp, "create_transfer_charge", AsyncMock(side_effect=PaystackAmountMismatch("wrong"))) as charge, \
             patch.object(whatsapp, "cancel_pending_order", AsyncMock()) as cancel, \
             patch.object(whatsapp, "send_text", AsyncMock()) as send:
            await whatsapp.start_instant_transfer(state, self.restaurant, "2348012345678", "Customer")
        charge.assert_awaited_once()
        cancel.assert_awaited_once()
        self.assertEqual(send.await_args.args[-1], "We could not start this payment. Please try another payment method.")
        self.assertFalse(db.updates)


if __name__ == "__main__":
    unittest.main()
