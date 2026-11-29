"""Composite queries must match the migration schema, with friendly failures."""
import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "test-service-key")

import bot as bot_module
import whatsapp as whatsapp_module

SCHEMA = {
    "menu_items": {"id", "name", "price", "is_available", "item_type", "restaurant_id", "category_id", "inventory_count", "track_inventory", "is_available"},
    "modifier_groups": {"id", "menu_item_id", "name", "selection_mode", "min_select", "max_select", "allow_quantity", "display_order", "is_active"},
    "modifier_options": {"id", "group_id", "name", "price_delta", "unit_label", "is_available", "display_order"},
    "order_items": {"id", "order_id", "menu_item_id", "quantity", "unit_price", "subtotal"},
    "order_item_modifiers": {"id", "order_item_id", "modifier_option_id", "quantity", "unit_price", "subtotal"},
    "orders": {"id", "restaurant_id", "telegram_user_id", "customer_contact", "order_channel", "created_at"},
}


class Result:
    def __init__(self, data=None):
        self.data = data or []


class StrictQuery:
    FILTERS = {"eq", "neq", "in_", "gt", "gte", "lt", "lte", "is_", "like", "order"}

    def __init__(self, db, table):
        self.db = db
        self.table = table
        self.filters = []

    def _check(self, column):
        if not isinstance(column, str) or "." in column or column == "*":
            return
        if column not in SCHEMA.get(self.table, set()):
            raise RuntimeError(f"column {self.table}.{column} does not exist")

    def select(self, fields):
        for part in fields.split(","):
            name = part.strip().split("(")[0]
            if name and name != "*" and ":" not in name:
                self._check(name)
        return self

    def eq(self, column, value):
        self._check(column)
        self.filters.append((column, value))
        return self

    def neq(self, column, value):
        self._check(column)
        return self

    def in_(self, column, values):
        self._check(column)
        self.filters.append((column, values))
        return self

    def order(self, column, **_kwargs):
        self._check(column.split()[0] if isinstance(column, str) else column)
        return self

    def limit(self, *_args):
        return self

    def single(self):
        return self

    def execute(self):
        if self.db.fail_table == self.table:
            raise RuntimeError("database unavailable")
        rows = self.db.rows.get(self.table, [])
        for column, value in self.filters:
            if isinstance(value, (list, tuple, set)):
                rows = [row for row in rows if row.get(column) in value]
            else:
                rows = [row for row in rows if row.get(column) == value]
        return Result([dict(row) for row in rows])


class StrictDB:
    def __init__(self, rows=None, fail_table=None):
        self.rows = rows or {}
        self.fail_table = fail_table
        self.calls = []

    def table(self, name):
        self.calls.append(name)
        return StrictQuery(self, name)


class FakeState:
    def __init__(self, data, supabase=None):
        self.data = data
        self.supabase = supabase
        self.phone_number = "2348012345678"

    async def get_data(self):
        return dict(self.data)

    async def update_data(self, **kwargs):
        self.data.update(kwargs)
        return dict(self.data)

    async def set_state(self, state):
        self.state = state


def group(group_id, name="Protein", minimum=1, maximum=None, mode="single", options=()):
    return {
        "id": group_id, "menu_item_id": "item-1", "name": name,
        "selection_mode": mode, "min_select": minimum, "max_select": maximum,
        "allow_quantity": False, "display_order": 0, "is_active": True,
        "modifier_options": [
            {"id": option_id, "group_id": group_id, "name": f"Opt {option_id}",
             "price_delta": 100, "unit_label": None, "is_available": True, "display_order": index}
            for index, option_id in enumerate(options)
        ],
    }


class TelegramScopeTests(unittest.IsolatedAsyncioTestCase):
    def _db(self, restaurant_id="r1", fail_table=None):
        rows = {
            "menu_items": [{"id": "item-1", "name": "Combo", "price": 1000,
                            "is_available": True, "restaurant_id": restaurant_id}],
            "modifier_groups": [
                {"id": "g1", "menu_item_id": "item-1", "name": "Protein", "min_select": 1,
                 "max_select": None, "selection_mode": "single", "allow_quantity": False,
                 "display_order": 0, "is_active": True},
                {"id": "g2", "menu_item_id": "item-2", "name": "Other", "min_select": 1,
                 "max_select": None, "selection_mode": "single", "allow_quantity": False,
                 "display_order": 0, "is_active": True},
            ],
            "modifier_options": [
                {"id": "o1", "group_id": "g1", "name": "Goat", "price_delta": 100,
                 "unit_label": None, "is_available": True, "display_order": 0},
                {"id": "o2", "group_id": "g2", "name": "Other", "price_delta": 100,
                 "unit_label": None, "is_available": True, "display_order": 0},
            ],
        }
        return StrictDB(rows, fail_table=fail_table)

    async def test_group_fetch_uses_parent_item_and_no_restaurant_filter_on_groups(self):
        db = self._db()
        with patch.object(bot_module, "supabase", db):
            groups = await bot_module.tg_fetch_groups("item-1", "r1")
        self.assertEqual([group["id"] for group in groups], ["g1"])
        self.assertEqual([option["id"] for option in groups[0]["modifier_options"]], ["o1"])

    async def test_other_restaurant_item_returns_no_groups(self):
        db = self._db(restaurant_id="r2")
        with patch.object(bot_module, "supabase", db):
            self.assertEqual(await bot_module.tg_fetch_groups("item-1", "r1"), [])

    async def test_db_error_shows_friendly_message_without_touching_cart(self):
        db = self._db(fail_table="modifier_groups")
        state = FakeState({"cart": {"keep": {"name": "Rice"}}, "restaurant_id": "r1"})
        callback = SimpleNamespace(
            from_user=SimpleNamespace(id=42),
            message=SimpleNamespace(edit_text=AsyncMock()),
            answer=AsyncMock(),
        )
        with patch.object(bot_module, "supabase", db), \
             patch.object(bot_module.logger if hasattr(bot_module, "logger") else bot_module.logging, "error") as log:
            await bot_module.start_composite_item(callback, state, "item-1")
        callback.message.edit_text.assert_awaited_once_with(
            bot_module.COMPOSITE_LOAD_ERROR, parse_mode="HTML"
        )
        self.assertEqual(state.data["cart"], {"keep": {"name": "Rice"}})
        joined = " ".join(str(call) for call in log.call_args_list)
        self.assertIn("item-1", joined)
        self.assertIn("r1", joined)


class ReadabilityTests(unittest.IsolatedAsyncioTestCase):
    def test_bold_instruction_lines_and_step_counter_on_both_channels(self):
        single = {"id": "g", "name": "Protein", "min_select": 1, "max_select": 1, "selection_mode": "single"}
        up_to = {"id": "g", "name": "Sides", "min_select": 0, "max_select": 3, "selection_mode": "multi"}
        self.assertEqual(bot_module.tg_composite_instruction(single), "Choose 1 for Protein")
        self.assertEqual(bot_module.tg_composite_instruction(up_to), "Choose up to 3 Sides")
        self.assertEqual(whatsapp_module.modifier_instruction_text(single), "Choose 1 for Protein")
        self.assertEqual(whatsapp_module.modifier_instruction_text(up_to), "Choose up to 3 Sides")
        text, _ = bot_module.build_group_prompt(single, group_index=1, total_groups=3)
        self.assertTrue(text.startswith("<b>Choose 1 for Protein</b>"))
        self.assertIn("Step 2 of 3", text)

    async def test_whatsapp_body_is_bold_numbered_and_within_meta_limits(self):
        options = [
            {"id": f"o{i}", "group_id": "g1", "name": f"A long option name number {i}",
             "price_delta": 10, "unit_label": None, "is_available": True, "display_order": i}
            for i in range(25)
        ]
        db = StrictDB({
            "menu_items": [{"id": "item-1", "name": "Combo", "price": 1000,
                            "is_available": True, "restaurant_id": "r1"}],
            "modifier_groups": [group("g1", name="Protein", minimum=1, maximum=None, mode="multi", options=())],
            "modifier_options": options,
        })
        state = FakeState({
            "active_unit": {
                "menu_item_id": "item-1", "walk_ids": ["g1", "g2", "g3"],
                "group_index": 0, "selections": {}, "option_page": 0,
                "auto_groups": [],
            },
            "modifier_note": None,
        }, supabase=db)
        restaurant = {"id": "r1", "whatsapp_phone_number_id": "phone", "whatsapp_access_token": "token"}
        with patch.object(whatsapp_module, "send_list", AsyncMock()) as send:
            await whatsapp_module.render_modifier_group(state, restaurant, "234")
        body = send.await_args.args[3]
        rows = send.await_args.args[5]
        self.assertIn("*Choose 1 for Protein*", body)
        self.assertIn("Step 1 of 3", body)  # no Back on the first group
        self.assertLessEqual(len(body), 1024)
        self.assertLessEqual(len(rows), 10)
        self.assertTrue(any(row["id"].startswith("mod:g1:") for row in rows))
        self.assertNotIn("mod_back", [row["id"] for row in rows])
        back_rows, _, _ = whatsapp_module.build_modifier_rows(
            "g1", group("g1", minimum=1, mode="multi", options=("a", "b")),
            options, 0, group_index=1, total_groups=3, done_allowed=True,
        )
        self.assertIn("mod_back", [row["id"] for row in back_rows])
        for row in rows + back_rows:
            self.assertLessEqual(len(row["title"]), 24)
            self.assertLessEqual(len(row.get("description", "")), 72)


if __name__ == "__main__":
    unittest.main()
