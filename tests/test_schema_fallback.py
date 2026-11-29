"""Survive a deployment that runs before its additive migrations are applied."""
import inspect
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
import paystack_transfer as paystack_module
import whatsapp as whatsapp_module


class MissingColumnError(Exception):
    """Supabase/PostgREST style missing-column failure."""

    code = "42703"

    def __init__(self, column="restaurants.commission_percentage"):
        super().__init__(f"column {column} does not exist")


class FailingQuery:
    def __init__(self, column):
        self.column = column

    def select(self, *_args):
        return self

    def eq(self, *_args):
        return self

    def limit(self, *_args):
        return self

    def execute(self):
        raise MissingColumnError(self.column)


class FailingDB:
    def __init__(self, column="restaurants.commission_percentage"):
        self.column = column

    def table(self, _name):
        return FailingQuery(self.column)


class RecordingDB:
    """Record the exact select string the WhatsApp restaurant lookup asks for."""

    def __init__(self, rows):
        self.rows = rows
        self.selects = []

    def table(self, name):
        return RecordingQuery(self, name)


class RecordingQuery:
    def __init__(self, db, table_name):
        self.db = db
        self.table_name = table_name

    def select(self, columns):
        self.db.selects.append(columns)
        return self

    def eq(self, *_args):
        return self

    def execute(self):
        return SimpleNamespace(data=[dict(row) for row in self.db.rows.get(self.table_name, [])])


class InsertDB:
    def __init__(self, fail_first=True):
        self.fail_first = fail_first
        self.inserts = []

    def table(self, _name):
        return self

    def insert(self, row):
        self.inserts.append(dict(row))
        if self.fail_first and len(self.inserts) == 1:
            raise MissingColumnError("payments.charged_amount")
        return self

    def execute(self):
        return SimpleNamespace(data=[])


class ProbeDB:
    def __init__(self, missing=()):
        self.missing = set(missing)
        self.probed = []

    def table(self, name):
        return ProbeQuery(self, name)


class ProbeQuery:
    def __init__(self, db, table_name):
        self.db = db
        self.table_name = table_name
        self.column = None

    def select(self, column):
        self.column = column
        return self

    def limit(self, *_args):
        return self

    def execute(self):
        key = (self.table_name, self.column)
        self.db.probed.append(key)
        if key in self.db.missing:
            raise MissingColumnError(f"{self.table_name}.{self.column}")
        return SimpleNamespace(data=[])


class SchemaFallbackTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        bot_module._COMMISSION_COLUMN_WARNING_EMITTED = False
        paystack_module._PAYMENT_LEGACY_WARNING_EMITTED = False

    def tearDown(self):
        bot_module._COMMISSION_COLUMN_WARNING_EMITTED = False
        paystack_module._PAYMENT_LEGACY_WARNING_EMITTED = False

    async def test_missing_commission_column_yields_zero_and_one_warning(self):
        with patch.object(bot_module, "supabase", FailingDB()), \
             self.assertLogs(level="WARNING") as logs:
            first = await bot_module.get_restaurant_commission_percentage("restaurant-1")
            second = await bot_module.get_restaurant_commission_percentage("restaurant-1")
        self.assertEqual(first, Decimal(0))
        self.assertEqual(second, Decimal(0))
        warnings = [line for line in logs.output
                    if "commission_percentage column unavailable, defaulting to 0" in line]
        self.assertEqual(len(warnings), 1)

    async def test_whatsapp_restaurant_lookup_does_not_select_commission(self):
        db = RecordingDB({"restaurants": [{
            "id": "restaurant-1", "whatsapp_phone_number_id": "phone-id",
            "whatsapp_access_token": "token", "whatsapp_addon_enabled": False,
        }]})
        payload = {"entry": [{"changes": [{"value": {
            "metadata": {"phone_number_id": "phone-id"},
            "messages": [{"id": "message-1", "from": "2348012345678"}],
        }}]}]}
        with patch.object(whatsapp_module, "already_processed", AsyncMock(return_value=False)), \
             patch.object(whatsapp_module, "send_text", AsyncMock()), \
             patch.object(bot_module, "supabase", db):
            await whatsapp_module.handle_whatsapp_webhook(payload, db, SimpleNamespace())
        self.assertTrue(db.selects)
        for columns in db.selects:
            self.assertNotIn("commission_percentage", columns)

    def test_payment_insert_retries_with_legacy_columns(self):
        charge = paystack_module.compute_paystack_charge(Decimal("5400"), "card", Decimal(0))
        current, legacy = paystack_module.payment_insert_rows(
            charge, "order-1", "restaurant-1", "ACCT_test", "card"
        )
        self.assertIn("charged_amount", current)
        self.assertNotIn("charged_amount", legacy)
        db = InsertDB()
        with self.assertLogs(level="WARNING") as logs:
            paystack_module.insert_payment_with_schema_fallback(db, current, legacy)
        self.assertEqual(len(db.inserts), 2)
        self.assertEqual(db.inserts[0], current)
        self.assertEqual(db.inserts[1], legacy)
        self.assertEqual(db.inserts[1]["amount"], str(charge.charged_amount))
        self.assertEqual(db.inserts[1]["order_id"], "order-1")
        self.assertEqual(db.inserts[1]["restaurant_id"], "restaurant-1")
        self.assertEqual(len([line for line in logs.output if "legacy payment columns" in line]), 1)

    def test_payment_insert_reraises_unrelated_errors(self):
        charge = paystack_module.compute_paystack_charge(Decimal("5400"), "card", Decimal(0))
        current, legacy = paystack_module.payment_insert_rows(
            charge, "order-1", "restaurant-1", "ACCT_test", "card"
        )
        db = InsertDB(fail_first=False)
        with patch.object(db, "insert", side_effect=RuntimeError("connection lost")):
            with self.assertRaises(RuntimeError):
                paystack_module.insert_payment_with_schema_fallback(db, current, legacy)
        self.assertFalse(paystack_module._PAYMENT_LEGACY_WARNING_EMITTED)

    async def test_startup_schema_check_reports_missing_columns_without_raising(self):
        missing = {
            ("payments", "charged_amount"),
            ("restaurants", "commission_percentage"),
        }
        db = ProbeDB(missing)
        with self.assertLogs(level="WARNING") as logs:
            result = await bot_module.check_recent_migration_columns(db)
        self.assertIn(("payments", "charged_amount"), db.probed)
        self.assertIn(("restaurants", "commission_percentage"), db.probed)
        self.assertEqual(len(result), 2)
        joined = " ".join(logs.output)
        self.assertIn("payments.charged_amount", joined)
        self.assertIn("restaurants.commission_percentage", joined)
        self.assertIn("019_Add_Paystack_Charge_Split.sql", joined)

    async def test_startup_schema_check_is_silent_when_schema_is_current(self):
        with patch.object(bot_module, "logging") as log:
            result = await bot_module.check_recent_migration_columns(ProbeDB())
        self.assertEqual(result, [])
        log.warning.assert_not_called()

    def test_startup_schedules_schema_check_in_background(self):
        self.assertIn("create_task(check_recent_migration_columns",
                      inspect.getsource(main_module.on_startup))


if __name__ == "__main__":
    unittest.main()
