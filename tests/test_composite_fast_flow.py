"""Shortened composite flows on WhatsApp and Telegram, without network access."""
import os
import unittest
from unittest.mock import AsyncMock, patch

os.environ.setdefault("TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "test-service-key")

import bot as bot_module
import whatsapp as whatsapp_module


def group(group_id, *, minimum=0, maximum=None, mode="single", quantity=False, options=()):
    return {
        "id": group_id,
        "name": f"Group {group_id}",
        "min_select": minimum,
        "max_select": maximum,
        "selection_mode": mode,
        "allow_quantity": quantity,
        "is_active": True,
        "display_order": 0,
        "modifier_options": [
            {
                "id": option_id, "name": f"Option {option_id}", "price_delta": 100,
                "unit_label": None, "is_available": True, "display_order": index,
            }
            for index, option_id in enumerate(options)
        ],
    }


class Result:
    def __init__(self, data):
        self.data = data or []


class Query:
    def __init__(self, db, table):
        self.db, self.table = db, table
        self.filters = []

    def select(self, *_):
        return self

    def eq(self, key, value):
        self.filters.append((key, value))
        return self

    def in_(self, *_):
        return self

    def order(self, *_args, **_kwargs):
        return self

    def limit(self, *_):
        return self

    def execute(self):
        return Result(self.db.rows.get(self.table, []))


class FakeDB:
    def __init__(self, rows=None):
        self.rows = rows or {}

    def table(self, name):
        return Query(self, name)


class FakeState:
    def __init__(self, data):
        self.data = data

    async def get_data(self):
        return dict(self.data)

    async def update_data(self, **kwargs):
        self.data.update(kwargs)
        return dict(self.data)

    async def set_state(self, state):
        self.state = state


class WhatsAppHelperTests(unittest.TestCase):
    def test_forced_auto_select_of_single_option_required_group(self):
        groups = [group("g1", minimum=1, options=("one",)), group("g2", minimum=2, options=("a", "b"))]
        picks = whatsapp_module.forced_modifier_picks(groups[0])
        self.assertEqual([p["option_id"] for p in picks], ["one"])
        self.assertEqual(picks[0]["quantity"], 1)
        self.assertEqual(len(whatsapp_module.forced_modifier_picks(groups[1])), 2)
        self.assertIsNone(whatsapp_module.forced_modifier_picks(group("g3", minimum=1, options=("a", "b"))))

    def test_optional_groups_sit_behind_one_extras_question(self):
        groups = [
            group("g1", minimum=1, options=("one",)),
            group("g2", minimum=0, options=("a", "b")),
            group("g3", minimum=0, options=("c", "d")),
        ]
        self.assertEqual(whatsapp_module.required_groups_after_auto(groups), [])
        self.assertEqual(len(whatsapp_module.optional_groups_after_auto(groups)), 2)
        self.assertEqual(whatsapp_module.composite_interaction_count(groups, extras=False), 1)
        new_count = whatsapp_module.composite_interaction_count(groups, extras=True)
        baseline_count = 3  # one tap per group in the old one-group-at-a-time flow
        self.assertEqual(new_count, 2)
        self.assertLess(new_count, baseline_count)

    def test_pagination_rows_stay_within_meta_limits(self):
        for count in (8, 9, 25):
            with self.subTest(count=count):
                options = [
                    {"id": f"o{i}", "name": f"A very long option name number {i}",
                     "price_delta": 123456, "unit_label": "an excessively long unit label here",
                     "is_available": True}
                    for i in range(count)
                ]
                rows, page, pages = whatsapp_module.build_modifier_rows(
                    "g1", group("g1", minimum=1, maximum=2, mode="multi", options=("x",)),
                    options, 0, group_index=1, total_groups=3, done_allowed=True,
                )
                self.assertLessEqual(len(rows), 10)
                self.assertGreaterEqual(pages, 1 if count <= 8 else 2)
                self.assertIn({"id": "mod_back", "title": "Back"}, rows)
                self.assertIn({"id": "mod_done", "title": "Done"}, rows)
                for row in rows:
                    self.assertLessEqual(len(row["title"]), 24)
                    self.assertLessEqual(len(row.get("description", "")), 72)
                if count > 8:
                    self.assertIn({"id": "mod_more", "title": "More options"}, rows)

    def test_done_hidden_until_minimum_and_max_stops_automatically(self):
        g = group("g1", minimum=2, maximum=2, mode="multi", options=("a", "b", "c"))
        rows, _, _ = whatsapp_module.build_modifier_rows(
            "g1", g, g["modifier_options"], 0, done_allowed=False
        )
        self.assertNotIn("mod_done", [row["id"] for row in rows])
        rows, _, _ = whatsapp_module.build_modifier_rows(
            "g1", g, g["modifier_options"], 0, done_allowed=True
        )
        self.assertIn("mod_done", [row["id"] for row in rows])
        self.assertIsNotNone(whatsapp_module.validate_group_selection(g, [{}]))
        self.assertIsNone(whatsapp_module.validate_group_selection(g, [{}, {}]))

    def test_summary_text_under_meta_limit_and_shape_unchanged(self):
        selections = {
            "g1": [whatsapp_module.modifier_pick({"id": "a", "name": "A", "price_delta": 100}, 2)],
            "g2": [whatsapp_module.modifier_pick({"id": "b", "name": "B", "price_delta": 50}, 1)],
        }
        text, line = whatsapp_module.build_composite_summary("1200", "Swallow Combo", 3, selections)
        self.assertLessEqual(len(text), 1024)
        self.assertIn("Line total", text)
        self.assertIn("all units", text)
        self.assertEqual(set(line), {"name", "price", "qty", "modifiers", "menu_item_id"})
        self.assertEqual(line["modifiers"], selections)


class WhatsAppFlowTests(unittest.IsolatedAsyncioTestCase):
    def _state(self, group_id="g1"):
        g = group(group_id, minimum=1, options=("one", "two"))
        return FakeState({
            "active_unit": {
                "menu_item_id": "item-1", "walk_ids": [group_id], "group_index": 0,
                "selections": {}, "option_page": 0, "auto_groups": [],
            },
        }), g

    async def test_invalid_reply_id_for_other_group_is_rejected(self):
        state, g = self._state()
        restaurant = {"id": "r", "whatsapp_phone_number_id": "phone", "whatsapp_access_token": "token"}
        with patch.object(whatsapp_module, "fetch_composite_groups", AsyncMock(return_value=[g])), \
             patch.object(whatsapp_module, "render_modifier_group", AsyncMock()) as render:
            await whatsapp_module.handle_modifier_reply("mod:g2:one", state, restaurant, "234")
        self.assertEqual(state.data["modifier_note"], "Please choose an option from the current list.")
        render.assert_awaited_once()

    async def test_back_moves_to_previous_group(self):
        g1 = group("g1", minimum=1, options=("one",))
        g2 = group("g2", minimum=1, options=("two",))
        state = FakeState({
            "active_unit": {
                "menu_item_id": "item-1", "walk_ids": ["g1", "g2"], "group_index": 1,
                "selections": {}, "option_page": 2, "auto_groups": [],
            },
        })
        with patch.object(whatsapp_module, "fetch_composite_groups", AsyncMock(return_value=[g1, g2])), \
             patch.object(whatsapp_module, "render_modifier_group", AsyncMock()) as render:
            await whatsapp_module.handle_modifier_reply("mod_back", state, {"id": "r"}, "234")
        self.assertEqual(state.data["active_unit"]["group_index"], 0)
        self.assertEqual(state.data["active_unit"]["option_page"], 0)
        render.assert_awaited_once()

    async def test_same_as_last_time_requires_still_available_options(self):
        previous_row = {
            "order_items": [{
                "menu_item_id": "item-1",
                "order_item_modifiers": [{
                    "modifier_option_id": "o1", "quantity": 2,
                    "modifier_options": {"id": "o1", "name": "Protein", "price_delta": 100,
                                         "is_available": True},
                }],
            }],
        }
        groups = [group("g1", minimum=1, options=("o1",))]
        state = FakeState({})
        state.supabase = FakeDB({"orders": [previous_row]})
        selections, unavailable = await whatsapp_module.find_previous_modifier_selections(
            state, {"id": "r1"}, "234", "item-1", groups
        )
        self.assertEqual(selections["g1"][0]["quantity"], 2)
        self.assertEqual(unavailable, [])
        previous_row["order_items"][0]["order_item_modifiers"][0]["modifier_options"]["is_available"] = False
        selections, unavailable = await whatsapp_module.find_previous_modifier_selections(
            state, {"id": "r1"}, "234", "item-1", groups
        )
        self.assertIsNone(selections)
        self.assertEqual(unavailable, ["Protein"])


class TelegramHelperTests(unittest.IsolatedAsyncioTestCase):
    def test_telegram_forced_and_callback_length(self):
        g = group("g1", minimum=1, options=("one",))
        picks = bot_module.tg_forced_picks(g)
        self.assertEqual([p["option_id"] for p in picks], ["one"])
        for data in ("crepeat_same", "cextras_yes", "cadd", "cchange", "mod_back",
                     "mod_pick:12345678-1234-1234-1234-123456789012"):
            self.assertLessEqual(len(data.encode()), 64)

    def test_telegram_summary_and_old_callback_ids_registered(self):
        text, total = bot_module.tg_composite_summary(
            "Combo", 2, {"g1": [bot_module.tg_modifier_pick({"id": "a", "name": "A", "price_delta": 100})]}, 500
        )
        self.assertLessEqual(len(text), 1024)
        self.assertIn("all units", text)
        self.assertEqual(total, 600)
        callbacks = [
            handler.callback for handler in bot_module.dp.callback_query.handlers
        ]
        self.assertIn(bot_module.on_option_picked, callbacks)
        self.assertIn(bot_module.on_modifier_quantity_button, callbacks)
        self.assertIn(bot_module.on_group_done, callbacks)
        self.assertIn(bot_module.on_stale_modifier_button, callbacks)

    async def test_telegram_previous_modifiers_scoped_to_user(self):
        row = {
            "order_items": [{
                "menu_item_id": "item-1",
                "order_item_modifiers": [{
                    "modifier_option_id": "o1", "quantity": 1,
                    "modifier_options": {"id": "o1", "name": "Soup", "price_delta": 0,
                                         "is_available": True},
                }],
            }],
        }
        with patch.object(bot_module, "supabase", FakeDB({"orders": [row]})):
            selections, unavailable = await bot_module.tg_find_previous_modifiers(
                42, "r1", "item-1", [group("g1", minimum=1, options=("o1",))]
            )
        self.assertEqual(selections["g1"][0]["name"], "Soup")
        self.assertEqual(unavailable, [])


if __name__ == "__main__":
    unittest.main()
