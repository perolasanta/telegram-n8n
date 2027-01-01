"""Exact Decimal assertions for the shared Paystack charge/split calculation."""

import os
import unittest
from decimal import Decimal
from unittest.mock import patch

os.environ.setdefault("TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "test-service-key")

import bot
import paystack_transfer as pt


TOTALS = (
    "100", "1000", "2400", "2450", "2480", "2490", "2500",
    "2600", "5400", "7700", "25000", "130000", "200000",
)


class FakeResponse:
    status_code = 200

    def json(self):
        return {"status": True, "data": {"authorization_url": "https://checkout.example/x"}}


class FakePaystackClient:
    def __init__(self, captured):
        self.captured = captured

    async def post(self, url, headers=None, json=None):
        self.captured.update(json or {})
        self.captured["headers"] = headers
        return FakeResponse()


class FakeAmountDB:
    """Minimal payments lookup used by the pre-request amount assertion."""

    def __init__(self, charged_amount, restaurant_id="restaurant-1"):
        self.row = {
            "charged_amount": str(charged_amount),
            "amount": str(charged_amount),
            "restaurant_id": restaurant_id,
            "channel": "card",
        }

    def table(self, name):
        assert name == "payments"
        return self

    def select(self, fields):
        return self

    def eq(self, key, value):
        return self

    def limit(self, count):
        return self

    def execute(self):
        return type("Result", (), {"data": [self.row]})()


class ChargeFormulaTests(unittest.TestCase):
    def test_all_boundaries_both_channels(self):
        for channel in ("card", "transfer"):
            for value in TOTALS:
                with self.subTest(channel=channel, total=value):
                    total = Decimal(value)
                    charge = pt.compute_paystack_charge(total, channel)
                    self.assertEqual(charge.commission, Decimal("0.00"))
                    self.assertEqual(charge.commission_kobo, 0)
                    # Zero commission: the subaccount receives the exact order total.
                    self.assertEqual(charge.subaccount_share, total)
                    self.assertEqual(charge.subaccount_share_kobo, int(total * 100))
                    # Whole-naira amounts and the exact split for the subaccount.
                    self.assertEqual(charge.charged_amount, charge.charged_amount.to_integral_value())
                    self.assertEqual(charge.charged_amount_kobo % 100, 0)
                    self.assertEqual(charge.subaccount_share_kobo, int(total * 100))
                    # The main account keeps at least the actual Paystack fee.
                    self.assertGreaterEqual(charge.transaction_charge_kobo, charge.paystack_fee_kobo)
                    self.assertEqual(charge.paystack_fee, pt.paystack_fee(charge.charged_amount, channel))
                    net = charge.charged_amount - pt.paystack_fee(charge.charged_amount, channel)
                    self.assertGreaterEqual(net, total)
                    self.assertIsInstance(charge.charged_amount_kobo, int)

    def test_exact_decimal_values(self):
        expected = {
            "100": ("102", "1.53", 200),
            "1000": ("1016", "15.24", 1600),
            "2400": ("2437", "36.56", 3700),
            "2450": ("2488", "37.32", 3800),
            "2480": ("2620", "139.30", 14000),
            "2490": ("2630", "139.45", 14000),
            "2500": ("2640", "139.60", 14000),
            "2600": ("2742", "141.13", 14200),
            "5400": ("5584", "183.76", 18400),
            "7700": ("7919", "218.79", 21900),
            "25000": ("25483", "482.25", 48300),
            "130000": ("132000", "2000.00", 200000),
            "200000": ("202000", "2000.00", 200000),
        }
        for value, (amount, fee, kobo) in expected.items():
            for channel in ("card", "transfer"):
                with self.subTest(channel=channel, total=value):
                    charge = pt.compute_paystack_charge(Decimal(value), channel)
                    self.assertEqual(charge.charged_amount, Decimal(amount))
                    self.assertEqual(charge.paystack_fee, Decimal(fee))
                    self.assertEqual(charge.transaction_charge_kobo, kobo)

    def test_fee_formula_constants(self):
        # Sub-2500 amounts waive the flat fee; larger amounts cap at 2000.
        self.assertEqual(pt.paystack_fee(Decimal("100.00"), "card"), Decimal("1.50"))
        self.assertEqual(pt.paystack_fee(Decimal("2499.99"), "card"), Decimal("37.50"))
        self.assertEqual(pt.paystack_fee(Decimal("2500.00"), "card"), Decimal("137.50"))
        self.assertEqual(pt.paystack_fee(Decimal("200000.00"), "transfer"), Decimal("2000.00"))

    def test_commission_is_optional_per_restaurant(self):
        for value in (None, 0, "0", Decimal("0")):
            charge = pt.compute_paystack_charge(Decimal("1000"), "card", value)
            self.assertEqual(charge.commission, Decimal("0.00"))
            self.assertEqual(charge.transaction_charge_kobo, 1600)
            self.assertGreaterEqual(charge.transaction_charge_kobo, charge.paystack_fee_kobo)
        charge = pt.compute_paystack_charge(Decimal("1000"), "card", "5")
        self.assertEqual(charge.commission, Decimal("50.00"))
        self.assertEqual(charge.paystack_fee, Decimal("15.24"))
        self.assertEqual(charge.transaction_charge_kobo, 6600)
        self.assertEqual(charge.subaccount_share_kobo, 95000)
        self.assertEqual(charge.subaccount_share, Decimal("950.00"))

    def test_payment_fields_and_breakdown(self):
        charge = pt.compute_paystack_charge(Decimal("2400"), "card")
        self.assertEqual(pt.payment_amount_fields(charge), {
            "amount": "2437", "charged_amount": "2437",
            "order_total": "2400.00", "fee": "36.56", "commission": "0.00",
        })
        for channel in ("telegram", "whatsapp"):
            text = pt.build_payment_breakdown_text(charge, channel)
            self.assertIn("Order total: ₦2,400\n", text)
            self.assertIn("Payment processing fee (Paystack): ₦37\n", text)
            expected = "Total to pay: <b>₦2,437</b>" if channel == "telegram" else "Total to pay: *₦2,437*"
            self.assertIn(expected, text)


class PayloadTests(unittest.IsolatedAsyncioTestCase):
    async def test_card_payload_uses_charged_amount_and_account_bearer(self):
        charge = pt.compute_paystack_charge(Decimal("2400"), "card")
        captured = {}
        with patch.object(bot, "PAYSTACK_SECRET_KEY", "test-secret"), \
             patch.object(bot.http_clients, "get_paystack_client", lambda: FakePaystackClient(captured)):
            url = await bot.create_paystack_payment_link(
                "order-1", charge, "a@example.ng", "ACCT_x",
                db=FakeAmountDB(charge.charged_amount), restaurant_id="restaurant-1",
            )
        self.assertEqual(url, "https://checkout.example/x")
        self.assertEqual(captured["amount"], 243700)
        self.assertIsInstance(captured["amount"], int)
        self.assertEqual(captured["subaccount"], "ACCT_x")
        self.assertEqual(captured["transaction_charge"], 3700)
        self.assertEqual(captured["bearer"], "account")

    def test_transfer_payload_uses_charged_amount_and_account_bearer(self):
        restaurant = {"id": "r1", "paystack_subaccount_code": "ACCT_x", "commission_percentage": "5"}
        payload = pt.build_transfer_charge_payload(
            {"id": "order-1", "total_amount": "1000", "restaurant_id": "r1", "order_channel": "whatsapp"},
            restaurant, "a@example.ng",
        )
        charge = pt.compute_paystack_charge(Decimal("1000"), "transfer", "5")
        self.assertEqual(payload["amount"], charge.charged_amount_kobo)
        self.assertIsInstance(payload["amount"], int)
        self.assertEqual(payload["subaccount"], "ACCT_x")
        self.assertEqual(payload["transaction_charge"], charge.transaction_charge_kobo)
        self.assertEqual(payload["bearer"], "account")


if __name__ == "__main__":
    unittest.main()
