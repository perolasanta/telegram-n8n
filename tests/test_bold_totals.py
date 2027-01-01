"""Bold total amounts in customer-facing payment messages, per channel."""
import inspect
import os
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

os.environ.setdefault("TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "test-service-key")

from aiogram.types import Chat, Message, MessageEntity

import bot as bot_module
import whatsapp as whatsapp_module
from paystack_transfer import (
    bold_amount,
    build_order_status_text,
    build_payment_breakdown_text,
    compute_paystack_charge,
)

PENDING_ORDER = {"payment_status": "pending", "payment_method": "Paystack",
                 "order_status": "pending"}
PENDING_PAYMENT = {
    "status": "pending",
    "bank_name": "A<B & Bank",
    "account_name": "X<Y & Z",
    "account_number": "0123<456",
    "charged_amount": "5584",
    "expires_at": "2099-01-01T00:30:00Z",
}


class BoldAmountTests(unittest.TestCase):
    def test_channel_markup_and_no_double_bold(self):
        self.assertEqual(bold_amount("₦5,584", "telegram"), "<b>₦5,584</b>")
        self.assertEqual(bold_amount("₦5,584", "whatsapp"), "*₦5,584*")
        self.assertEqual(bold_amount("₦5,584", "plain"), "₦5,584")
        self.assertEqual(bold_amount("<b>₦5,584</b>", "telegram"), "<b>₦5,584</b>")
        self.assertEqual(bold_amount("*₦5,584*", "whatsapp"), "*₦5,584*")

    def test_breakdown_bolds_only_total_to_pay_per_channel(self):
        # Card and instant transfer share this builder.
        for flow in ("card", "transfer"):
            charge = compute_paystack_charge(Decimal("5400"), flow)
            telegram = build_payment_breakdown_text(charge, "telegram")
            whatsapp = build_payment_breakdown_text(charge, "whatsapp")
            self.assertIn("Total to pay: <b>₦5,584</b>", telegram)
            self.assertNotIn("*", telegram)
            self.assertIn("Total to pay: *₦5,584*", whatsapp)
            self.assertNotIn("<b>", whatsapp)
            # Order total and fee lines stay unbolded.
            self.assertIn("Order total: ₦5,400\n", telegram)
            self.assertIn("Order total: ₦5,400\n", whatsapp)

    def test_pending_status_amount_bold_and_bank_details_escaped(self):
        telegram = build_order_status_text(PENDING_ORDER, PENDING_PAYMENT, "telegram")
        self.assertIn("amount <b>₦5,584</b>", telegram)
        self.assertIn("A&lt;B &amp; Bank", telegram)
        self.assertIn("X&lt;Y &amp; Z", telegram)
        self.assertIn("0123&lt;456", telegram)
        self.assertNotIn("A<B", telegram)
        self.assertNotIn("*", telegram)

        whatsapp = build_order_status_text(PENDING_ORDER, PENDING_PAYMENT, "whatsapp")
        self.assertIn("Amount: *₦5,584*", whatsapp)
        self.assertIn("A<B & Bank", whatsapp)
        self.assertNotIn("<b>", whatsapp)
        self.assertNotIn("&lt;", whatsapp)

        # Callback alerts are plain text.
        plain = build_order_status_text(PENDING_ORDER, PENDING_PAYMENT, "plain")
        self.assertIn("amount ₦5,584", plain)
        self.assertIn("A<B & Bank", plain)
        self.assertNotIn("<b>", plain)
        self.assertNotIn("*", plain)
        self.assertNotIn("&lt;", plain)


class HandlerWiringTests(unittest.TestCase):
    """Every payment method's customer message bolds its total per channel."""

    def assert_telegram(self, func, needle):
        source = inspect.getsource(func)
        self.assertIn(needle, source, func.__name__)
        self.assertIn('parse_mode="HTML"', source, func.__name__)

    def test_telegram_payment_methods(self):
        cases = [
            (bot_module.confirm_order, "bold_amount"),
            (bot_module.payment_cash, "bold_amount"),
            (bot_module.payment_delivery, "bold_amount"),
            (bot_module.payment_bank, "bold_amount"),
            (bot_module.receive_payment_proof, "bold_amount"),
            (bot_module.payment_paystack, "build_payment_breakdown_text(charge, 'telegram')"),
            (bot_module.payment_instant_transfer, "build_payment_breakdown_text(charge, 'telegram')"),
            (bot_module.order_status, "bold_amount"),
        ]
        for func, needle in cases:
            with self.subTest(func=func.__name__):
                self.assert_telegram(func, needle)
                self.assertNotIn("'whatsapp'", inspect.getsource(func))

    def test_telegram_bank_details_escaped(self):
        source = inspect.getsource(bot_module.payment_bank)
        self.assertIn("tg_escape(restaurant_info['bank_name'])", source)
        self.assertIn("tg_escape(restaurant_info['account_number'])", source)
        self.assertIn("tg_escape(restaurant_info['account_name'])", source)
        source = inspect.getsource(bot_module.payment_instant_transfer)
        self.assertIn("tg_escape(details['bank_name'])", source)
        self.assertIn("tg_escape(details['account_name'])", source)

    def test_whatsapp_payment_methods(self):
        cases = [
            (whatsapp_module.request_payment_method, "bold_amount"),
            (whatsapp_module.handle_payment_selection, "bold_amount"),
            (whatsapp_module.create_and_send_order, "bold_amount"),
            (whatsapp_module.handle_payment_proof, "bold_amount"),
            (whatsapp_module.send_customer_order_status, "bold_amount"),
            (whatsapp_module.start_paystack_payment, "build_payment_breakdown_text(charge, 'whatsapp')"),
            (whatsapp_module.start_instant_transfer, "build_payment_breakdown_text(charge, 'whatsapp')"),
        ]
        for func, needle in cases:
            with self.subTest(func=func.__name__):
                source = inspect.getsource(func)
                self.assertIn(needle, source)
                self.assertNotIn("<b>", source)
                self.assertNotIn("'telegram'", source)

    def test_whatsapp_interactive_bodies_only(self):
        body = f"Total: {bold_amount('₦5,584', 'whatsapp')}"
        list_payload = whatsapp_module.build_list_payload(
            body, "Choose payment",
            [{"id": "pay_cash", "title": "Cash", "description": "Pay at pickup"}],
        )
        self.assertEqual(list_payload["interactive"]["body"]["text"], "Total: *₦5,584*")
        row = list_payload["interactive"]["action"]["sections"][0]["rows"][0]
        self.assertNotIn("*", row["title"])
        self.assertNotIn("*", row["description"])
        self.assertNotIn("*", list_payload["interactive"]["action"]["button"])

        buttons_payload = whatsapp_module.build_buttons_payload(
            body, [{"id": "pay_cash", "title": "Cash"}],
        )
        self.assertEqual(buttons_payload["interactive"]["body"]["text"], "Total: *₦5,584*")
        title = buttons_payload["interactive"]["action"]["buttons"][0]["reply"]["title"]
        self.assertNotIn("*", title)


class CheckPaymentEditTests(unittest.IsolatedAsyncioTestCase):
    async def test_edit_preserves_bold_and_escapes_bank_details(self):
        text = "Bank: A<B & Co\nTotal to pay: ₦5,584"
        offset = text.index("₦5,584")
        message = Message(
            message_id=7,
            date=datetime.now(timezone.utc),
            chat=Chat(id=42, type="private"),
            text=text,
            entities=[MessageEntity(type="bold", offset=offset, length=len("₦5,584"))],
        )
        fake_bot = SimpleNamespace(edit_message_text=AsyncMock(return_value=True))
        callback = SimpleNamespace(message=message)
        edited = await bot_module._remove_check_payment_button(
            callback, fake_bot, "Payment confirmed. Your order is being prepared."
        )
        self.assertTrue(edited)
        kwargs = fake_bot.edit_message_text.await_args.kwargs
        self.assertEqual(kwargs["parse_mode"], "HTML")
        self.assertIsNone(kwargs["reply_markup"])
        self.assertIn("Bank: A&lt;B &amp; Co", kwargs["text"])
        self.assertIn("Total to pay: <b>₦5,584</b>", kwargs["text"])
        self.assertIn("Payment confirmed.", kwargs["text"])
        self.assertNotIn("A<B", kwargs["text"])


if __name__ == "__main__":
    unittest.main()
