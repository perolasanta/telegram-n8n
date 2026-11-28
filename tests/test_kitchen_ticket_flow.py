"""Kitchen ticket keyboard, idempotency, resilient edit, and /order coverage."""
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "test-service-key")

import bot
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError


ORDER_ID = "9a15aaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def callbacks(markup):
    if markup is None:
        return []
    return [
        button.callback_data
        for row in markup.inline_keyboard
        for button in row
    ]


def order(**overrides):
    base = {
        "id": ORDER_ID,
        "restaurant_id": "restaurant-1",
        "order_type": "dine_in",
        "order_status": "pending",
        "payment_method": "Cash Payment",
        "payment_status": "confirmed",
        "dispatch_sent_at": None,
        "customer_name": "Ada",
        "total_amount": "2500",
        "restaurants": {
            "name": "Test Restaurant",
            "kitchen_chat_id": -1001,
            "manager_telegram_id": None,
            "dispatch_group_id": None,
        },
    }
    base.update(overrides)
    return base


class FakeChat:
    def __init__(self, chat_id=-1001):
        self.id = chat_id


class FakeMessage:
    def __init__(self, text="KITCHEN TICKET", photo=None, chat_id=-1001):
        self.text = text
        self.caption = text if photo else None
        self.photo = photo
        self.chat = FakeChat(chat_id)
        self.message_id = 77
        self.from_user = FakeUser()
        self.replies = []

    async def answer(self, text=None, reply_markup=None, **kwargs):
        self.replies.append({"text": text, "reply_markup": reply_markup})


class FakeUser:
    id = 4242
    username = "kitchen"


class FakeCallback:
    def __init__(self, data, message=None):
        self.data = data
        self.message = message or FakeMessage()
        self.from_user = FakeUser()
        self.answers = []

    async def answer(self, text=None, show_alert=False):
        self.answers.append((text, show_alert))


class FakeBot:
    def __init__(self, fail_edits=False, fail_times=0):
        self.fail_edits = fail_edits
        self.fail_times = fail_times
        self.edit_calls = 0
        self.sent = []

    async def edit_message_text(self, **kwargs):
        self.edit_calls += 1
        if self.fail_times and self.edit_calls <= self.fail_times:
            raise TelegramNetworkError(method="editMessageText", message="timed out")
        if self.fail_edits:
            raise TelegramBadRequest(method="editMessageText", message="Bad Request: message can't be edited")
        self.last_edit = kwargs

    async def edit_message_caption(self, **kwargs):
        self.edit_calls += 1
        if self.fail_edits:
            raise TelegramBadRequest(method="editMessageCaption", message="Bad Request: message can't be edited")
        self.last_edit = kwargs

    async def send_message(self, chat_id, text=None, reply_markup=None):
        self.sent.append({"chat_id": chat_id, "text": text, "reply_markup": reply_markup})
        return SimpleNamespace(message_id=999, chat=FakeChat(chat_id))


class KitchenKeyboardTests(unittest.TestCase):
    def test_bank_transfer_pending_shows_proof_controls_only(self):
        pending = order(payment_method="Bank Transfer", payment_status="pending")
        self.assertEqual(
            callbacks(bot.build_kitchen_keyboard(pending)),
            [f"confirm_pay_{ORDER_ID}", f"reject_pay_{ORDER_ID}"],
        )

    def test_bank_transfer_confirmed_shows_status_controls(self):
        confirmed = order(payment_method="Bank Transfer", payment_status="confirmed")
        self.assertEqual(callbacks(bot.build_kitchen_keyboard(confirmed)), [f"preparing_{ORDER_ID}"])

    def test_payment_row_overrides_order_payment_status(self):
        confirmed = order(payment_method="Bank Transfer", payment_status="confirmed")
        self.assertEqual(
            callbacks(bot.build_kitchen_keyboard(confirmed, {"status": "pending"})),
            [f"confirm_pay_{ORDER_ID}", f"reject_pay_{ORDER_ID}"],
        )

    def test_bank_transfer_rejected_has_no_controls(self):
        rejected = order(payment_method="Bank Transfer", payment_status="rejected")
        self.assertEqual(callbacks(bot.build_kitchen_keyboard(rejected)), [])

    def test_unconfirmed_paystack_has_no_controls(self):
        paystack = order(payment_method="Paystack", payment_status="pending")
        self.assertEqual(callbacks(bot.build_kitchen_keyboard(paystack)), [])

    def test_confirmed_paystack_follows_order_status(self):
        paystack = order(payment_method="Paystack", payment_status="confirmed")
        self.assertEqual(callbacks(bot.build_kitchen_keyboard(paystack)), [f"preparing_{ORDER_ID}"])

    def test_cash_and_pay_on_delivery_follow_order_status(self):
        for method in ("Cash Payment", "Pay on Delivery"):
            current = order(payment_method=method, payment_status="pending")
            self.assertEqual(callbacks(bot.build_kitchen_keyboard(current)), [f"preparing_{ORDER_ID}"])

    def test_received_behaves_like_pending(self):
        received = order(order_status="received")
        self.assertEqual(callbacks(bot.build_kitchen_keyboard(received)), [f"preparing_{ORDER_ID}"])

    def test_preparing_shows_ready(self):
        preparing = order(order_status="preparing")
        self.assertEqual(callbacks(bot.build_kitchen_keyboard(preparing)), [f"ready_{ORDER_ID}"])

    def test_ready_delivery_offers_dispatch_until_sent(self):
        ready = order(order_status="ready", order_type="delivery")
        self.assertEqual(callbacks(bot.build_kitchen_keyboard(ready)), [f"dispatch_{ORDER_ID}"])
        dispatched = order(order_status="ready", order_type="delivery", dispatch_sent_at="now")
        self.assertEqual(callbacks(bot.build_kitchen_keyboard(dispatched)), [])

    def test_ready_pickup_and_dine_in_have_no_controls(self):
        for order_type in ("pickup", "dine_in"):
            ready = order(order_status="ready", order_type=order_type)
            self.assertEqual(callbacks(bot.build_kitchen_keyboard(ready)), [])

    def test_terminal_states_have_no_controls(self):
        for status in ("delivered", "cancelled"):
            self.assertEqual(callbacks(bot.build_kitchen_keyboard(order(order_status=status))), [])


class KitchenHandlerTests(unittest.IsolatedAsyncioTestCase):
    async def test_preparing_twice_keeps_status_and_rerenders_ready(self):
        callback = FakeCallback(f"preparing_{ORDER_ID}")
        fake_bot = FakeBot()
        current = order(order_status="preparing")
        with patch.object(bot, "fetch_kitchen_order", return_value=current), \
             patch.object(bot, "claim_order_status") as claim, \
             patch.object(bot, "refresh_kitchen_order_board", AsyncMock()):
            await bot.handle_preparing(callback, fake_bot)

        claim.assert_not_called()
        self.assertEqual(current["order_status"], "preparing")
        self.assertEqual(callbacks(fake_bot.last_edit["reply_markup"]), [f"ready_{ORDER_ID}"])
        self.assertEqual(callback.answers[-1][0], "Already marked preparing")

    async def test_ready_never_moves_an_order_backwards(self):
        callback = FakeCallback(f"ready_{ORDER_ID}")
        fake_bot = FakeBot()
        current = order(order_status="ready", order_type="delivery")
        with patch.object(bot, "fetch_kitchen_order", return_value=current), \
             patch.object(bot, "claim_order_status") as claim, \
             patch.object(bot, "refresh_kitchen_order_board", AsyncMock()):
            await bot.handle_ready(callback, fake_bot)

        claim.assert_not_called()
        self.assertEqual(current["order_status"], "ready")
        self.assertEqual(callbacks(fake_bot.last_edit["reply_markup"]), [f"dispatch_{ORDER_ID}"])
        self.assertEqual(callback.answers[-1][0], "Already marked ready")

    async def test_preparing_claims_pending_and_appends_status(self):
        callback = FakeCallback(f"preparing_{ORDER_ID}")
        fake_bot = FakeBot()
        current = order(order_status="pending")
        with patch.object(bot, "fetch_kitchen_order", return_value=current), \
             patch.object(bot, "claim_order_status", return_value=True) as claim, \
             patch.object(bot, "notify_order_customer", AsyncMock()), \
             patch.object(bot, "refresh_kitchen_order_board", AsyncMock()):
            await bot.handle_preparing(callback, fake_bot)

        claim.assert_called_once()
        self.assertEqual(current["order_status"], "preparing")
        self.assertIn("Order marked as preparing", fake_bot.last_edit["text"])
        self.assertEqual(callbacks(fake_bot.last_edit["reply_markup"]), [f"ready_{ORDER_ID}"])


class ResilientEditTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_edit_posts_a_fresh_ticket(self):
        fake_bot = FakeBot(fail_edits=True)
        current = order(order_status="preparing")
        with patch.object(bot, "send_fresh_kitchen_ticket", AsyncMock(return_value=object())) as fresh, \
             self.assertLogs(level="WARNING"):
            edited = await bot.edit_kitchen_ticket(
                fake_bot, current, FakeMessage(), append_text="\n\n🍳 Order marked as preparing."
            )

        self.assertFalse(edited)
        fresh.assert_awaited_once()
        self.assertEqual(fresh.await_args.kwargs["chat_id"], -1001)

    async def test_network_error_is_retried_once(self):
        fake_bot = FakeBot(fail_times=1)
        current = order(order_status="preparing")
        with patch.object(bot, "send_fresh_kitchen_ticket", AsyncMock()) as fresh:
            edited = await bot.edit_kitchen_ticket(fake_bot, current, FakeMessage())

        self.assertTrue(edited)
        self.assertEqual(fake_bot.edit_calls, 2)
        fresh.assert_not_awaited()

    async def test_message_not_modified_counts_as_success(self):
        fake_bot = FakeBot()
        current = order()

        async def not_modified(**kwargs):
            raise TelegramBadRequest(method="editMessageText", message="Bad Request: message is not modified")

        fake_bot.edit_message_text = not_modified
        with patch.object(bot, "send_fresh_kitchen_ticket", AsyncMock()) as fresh:
            edited = await bot.edit_kitchen_ticket(fake_bot, current, FakeMessage())

        self.assertTrue(edited)
        fresh.assert_not_awaited()


class FakeOrderQuery:
    def __init__(self, rows):
        self.rows = rows
        self.filters = []
        self.scan_limit = None

    def select(self, *args, **kwargs):
        return self

    def eq(self, column, value):
        self.filters.append((column, value))
        return self

    def order(self, column, desc=False):
        return self

    def limit(self, value):
        self.scan_limit = value
        return self

    def execute(self):
        rows = [
            row for row in self.rows
            if all(row.get(column) == value for column, value in self.filters)
        ]
        return SimpleNamespace(data=rows[:self.scan_limit] if self.scan_limit else rows)


class FakeSupabase:
    def __init__(self, rows):
        self.rows = rows

    def table(self, name):
        assert name == "orders"
        return FakeOrderQuery(self.rows)


class OrderLookupTests(unittest.IsolatedAsyncioTestCase):
    async def test_short_id_lookup_is_tenant_scoped(self):
        rows = [
            order(id=ORDER_ID, restaurant_id="restaurant-1"),
            order(id=ORDER_ID, restaurant_id="restaurant-2"),
        ]
        with patch.object(bot, "supabase", FakeSupabase(rows)):
            found = bot.find_orders_by_short_id("restaurant-1", "9A15")

        self.assertEqual([row["restaurant_id"] for row in found], ["restaurant-1"])

    async def test_order_command_posts_ticket_for_short_id(self):
        message = FakeMessage(text="/order #9a15")
        fake_bot = FakeBot()
        with patch.object(bot, "resolve_staff_restaurant", return_value={"id": "restaurant-1", "kitchen_chat_id": -1001}), \
             patch.object(bot, "find_orders_by_short_id", return_value=[order()]), \
             patch.object(bot, "fetch_kitchen_order", return_value=order()), \
             patch.object(bot, "send_fresh_kitchen_ticket", AsyncMock(return_value=object())) as fresh:
            await bot.kitchen_order_lookup(message, fake_bot)

        fresh.assert_awaited_once()
        self.assertEqual(fresh.await_args.kwargs["chat_id"], -1001)
        self.assertIn("Ticket for #9A15 posted.", message.replies[-1]["text"])

    async def test_order_command_rejects_another_restaurants_order(self):
        message = FakeMessage(text="/order 9a15")
        fake_bot = FakeBot()
        other_tenant = order(restaurant_id="restaurant-2")
        with patch.object(bot, "resolve_staff_restaurant", return_value={"id": "restaurant-1", "kitchen_chat_id": -1001}), \
             patch.object(bot, "supabase", FakeSupabase([other_tenant])), \
             patch.object(bot, "send_fresh_kitchen_ticket", AsyncMock()) as fresh:
            await bot.kitchen_order_lookup(message, fake_bot)

        fresh.assert_not_awaited()
        self.assertIn("No order #9A15 found", message.replies[-1]["text"])

    async def test_order_command_handles_not_found(self):
        message = FakeMessage(text="/order 9a15")
        fake_bot = FakeBot()
        with patch.object(bot, "resolve_staff_restaurant", return_value={"id": "restaurant-1", "kitchen_chat_id": -1001}), \
             patch.object(bot, "find_orders_by_short_id", return_value=[]), \
             patch.object(bot, "send_fresh_kitchen_ticket", AsyncMock()) as fresh:
            await bot.kitchen_order_lookup(message, fake_bot)

        fresh.assert_not_awaited()
        self.assertIn("No order #9A15 found", message.replies[-1]["text"])

    async def test_order_command_lists_ambiguous_matches_as_buttons(self):
        message = FakeMessage(text="/order 9a15")
        fake_bot = FakeBot()
        matches = [
            order(id="9a15aaaa-1111-2222-3333-444444444444", order_status="pending"),
            order(id="9a15bbbb-1111-2222-3333-444444444444", order_status="preparing"),
        ]
        with patch.object(bot, "resolve_staff_restaurant", return_value={"id": "restaurant-1", "kitchen_chat_id": -1001}), \
             patch.object(bot, "find_orders_by_short_id", return_value=matches), \
             patch.object(bot, "send_fresh_kitchen_ticket", AsyncMock()) as fresh:
            await bot.kitchen_order_lookup(message, fake_bot)

        fresh.assert_not_awaited()
        markup = message.replies[-1]["reply_markup"]
        self.assertEqual(
            callbacks(markup),
            [f"orderpick_{matches[0]['id']}", f"orderpick_{matches[1]['id']}"],
        )

    async def test_order_command_refuses_unregistered_chat(self):
        message = FakeMessage(text="/order 9a15")
        fake_bot = FakeBot()
        with patch.object(bot, "resolve_staff_restaurant", return_value=None), \
             patch.object(bot, "send_fresh_kitchen_ticket", AsyncMock()) as fresh:
            await bot.kitchen_order_lookup(message, fake_bot)

        fresh.assert_not_awaited()
        self.assertIn("only works in a registered kitchen group", message.replies[-1]["text"])


if __name__ == "__main__":
    unittest.main()
