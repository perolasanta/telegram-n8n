"""Command-menu builders, plan and application tests (no real Telegram calls)."""
import inspect
import unittest
from types import SimpleNamespace

from aiogram.types import (
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeDefault,
)

import bot as bot_module
import main as main_module
import staff_guard
from command_menus import (
    ADMIN,
    ADMIN_SPECS,
    CUSTOMER_SPECS,
    DISPATCH,
    KITCHEN,
    MANAGER,
    build_admin_commands,
    build_customer_commands,
    build_kitchen_commands,
    build_manager_commands,
    build_menu_plan,
    clean_id,
    commands_for_role,
    refresh_menus_for_restaurant,
    apply_command_menus,
)


def names(commands):
    return [command.command for command in commands]


class BuilderTests(unittest.TestCase):
    def test_customer_commands_are_the_real_customer_handlers(self):
        self.assertEqual(
            names(build_customer_commands()),
            [name for name, _ in CUSTOMER_SPECS],
        )
        self.assertNotIn("start", staff_guard.STAFF_COMMANDS)
        self.assertTrue(set(names(build_customer_commands())).isdisjoint(
            staff_guard.STAFF_COMMANDS
        ))

    def test_role_lists_match_the_handler_derived_wording(self):
        self.assertEqual(names(build_kitchen_commands()), [
            "board", "menu", "order", "pending", "restock",
        ])
        self.assertEqual(names(build_manager_commands()), [
            "daily_report", "monthly_report", "order", "pending",
            "register_manager", "weekly_report",
        ])
        self.assertEqual(names(build_admin_commands()), [
            name for name, _ in ADMIN_SPECS
        ])

    def test_descriptions_are_short_and_commands_are_lowercase(self):
        for builder in (build_customer_commands, build_kitchen_commands,
                        build_manager_commands, build_admin_commands):
            for command in builder():
                self.assertEqual(command.command, command.command.lower())
                self.assertFalse(command.command.startswith("/"))
                self.assertTrue(command.description)
                self.assertLess(len(command.description), 256)

    def test_every_staff_command_has_a_role_menu(self):
        covered = set(names(build_kitchen_commands()))
        covered |= set(names(build_manager_commands()))
        covered |= set(names(build_admin_commands()))
        self.assertTrue(staff_guard.STAFF_COMMANDS.issubset(covered),
                        sorted(staff_guard.STAFF_COMMANDS - covered))

    def test_role_union_deduplicates_and_sorts(self):
        union = commands_for_role("admin+manager")
        self.assertEqual(names(union), sorted({command.command for command in union}))
        self.assertIn("daily_report", names(union))
        self.assertIn("activate", names(union))
        self.assertEqual(names(union).count("order"), 1)
        with self.assertRaises(ValueError):
            commands_for_role("rider")

    def test_dispatch_has_no_commands(self):
        with self.assertRaises(ValueError):
            commands_for_role(DISPATCH)


class IdAndPlanTests(unittest.TestCase):
    def test_clean_id_skips_blank_zero_and_non_numeric(self):
        self.assertEqual(clean_id(-100), -100)
        self.assertEqual(clean_id(" 42 "), 42)
        for value in (None, "", "   ", 0, "0", " 0 ", "abc", False):
            self.assertIsNone(clean_id(value), value)

    def test_plan_skips_invalid_ids_and_keeps_dispatch_with_no_menu(self):
        restaurants = [{
            "kitchen_chat_id": -100,
            "manager_telegram_id": 7,
            "dispatch_group_id": -200,
        }, {
            "kitchen_chat_id": None,
            "manager_telegram_id": "",
            "dispatch_group_id": 0,
        }, {
            "kitchen_chat_id": " -300 ",
            "manager_telegram_id": 7,  # duplicate manager
            "dispatch_group_id": None,
        }]
        plan = build_menu_plan(restaurants, admin_id="999")
        self.assertEqual(plan, [
            (-300, KITCHEN),
            (-100, KITCHEN),
            (7, MANAGER),
            (999, ADMIN),
            (-200, DISPATCH),
        ])

    def test_admin_who_is_also_manager_gets_the_union(self):
        plan = build_menu_plan([{"manager_telegram_id": 7}], admin_id=7)
        self.assertEqual(plan, [(7, "admin+manager")])
        self.assertIn("daily_report", names(commands_for_role(plan[0][1])))
        self.assertIn("activate", names(commands_for_role(plan[0][1])))

    def test_admin_menu_never_leaks_to_customer_scope(self):
        plan = build_menu_plan([], admin_id=5)
        self.assertEqual(plan, [(5, ADMIN)])
        self.assertTrue(set(names(commands_for_role(ADMIN))).isdisjoint(
            names(build_customer_commands())
        ))


class FakeBot:
    def __init__(self, fail_chat=None):
        self.set_calls = []
        self.delete_calls = []
        self.fail_chat = fail_chat

    async def set_my_commands(self, commands, scope=None):
        if self.fail_chat is not None and getattr(scope, "chat_id", None) == self.fail_chat:
            raise RuntimeError("chat not found")
        self.set_calls.append((names(commands), scope))
        return True

    async def delete_my_commands(self, scope=None):
        self.delete_calls.append(scope)
        return True


class FakeQuery:
    def __init__(self, rows, error=False):
        self.rows = rows
        self.error = error
        self.filter = None

    def select(self, *_args):
        return self

    def eq(self, key, value):
        self.filter = (key, value)
        return self

    def execute(self):
        if self.error:
            raise RuntimeError("supabase down")
        rows = self.rows
        if self.filter:
            key, value = self.filter
            rows = [row for row in rows if row.get(key) == value]
        return SimpleNamespace(data=rows)


class FakeSupabase:
    def __init__(self, rows, error=False):
        self.rows = rows
        self.error = error

    def table(self, _name):
        return FakeQuery(self.rows, self.error)


ROWS = [
    {
        "id": "r1",
        "kitchen_chat_id": -100,
        "manager_telegram_id": 7,
        "dispatch_group_id": -200,
    },
    {
        "id": "r2",
        "kitchen_chat_id": -300,
        "manager_telegram_id": "   ",
        "dispatch_group_id": None,
    },
]


class ApplyTests(unittest.IsolatedAsyncioTestCase):
    async def test_apply_sets_private_and_chat_scopes_and_clears_inherited(self):
        bot = FakeBot()
        await apply_command_menus(
            bot, supabase_client=FakeSupabase(ROWS), admin_id=999, delay=0
        )
        self.assertEqual(bot.set_calls[0][0], names(build_customer_commands()))
        self.assertIsInstance(bot.set_calls[0][1], BotCommandScopeAllPrivateChats)
        self.assertTrue(any(isinstance(s, BotCommandScopeDefault) for s in bot.delete_calls))
        self.assertTrue(any(isinstance(s, BotCommandScopeAllGroupChats) for s in bot.delete_calls))
        self.assertIn(-200, [getattr(s, "chat_id", None) for s in bot.delete_calls])
        set_chats = {getattr(scope, "chat_id", None): cmds for cmds, scope in bot.set_calls[1:]}
        self.assertEqual(set_chats[-100], names(build_kitchen_commands()))
        self.assertEqual(set_chats[-300], names(build_kitchen_commands()))
        self.assertEqual(set_chats[7], names(build_manager_commands()))
        self.assertEqual(set_chats[999], names(build_admin_commands()))

    async def test_one_chat_error_logs_warning_and_does_not_stop(self):
        bot = FakeBot(fail_chat=7)
        with self.assertLogs(level="WARNING") as logs:
            await apply_command_menus(
                bot, supabase_client=FakeSupabase(ROWS), admin_id=999, delay=0
            )
        text = " ".join(logs.output)
        self.assertIn("chat_id=7", text)
        self.assertIn("RuntimeError", text)
        set_chats = [getattr(scope, "chat_id", None) for _, scope in bot.set_calls]
        self.assertIn(-100, set_chats)
        self.assertIn(999, set_chats)

    async def test_supabase_failure_is_only_warned(self):
        bot = FakeBot()
        with self.assertLogs(level="WARNING") as logs:
            await apply_command_menus(
                bot, supabase_client=FakeSupabase(ROWS, error=True), delay=0
            )
        self.assertIn("COMMAND_MENUS refresh failed", " ".join(logs.output))
        self.assertEqual(bot.set_calls, [])

    async def test_targeted_refresh_only_touches_requested_tenant(self):
        bot = FakeBot()
        await refresh_menus_for_restaurant(
            "r1", bots=[bot], supabase_client=FakeSupabase(ROWS), admin_id=999, delay=0
        )
        set_chats = [getattr(scope, "chat_id", None) for _, scope in bot.set_calls]
        self.assertIn(-100, set_chats)
        self.assertNotIn(-300, set_chats)


class WiringTests(unittest.TestCase):
    def test_startup_refreshes_shared_and_delivery_bots_in_background(self):
        source = inspect.getsource(main_module.on_startup)
        self.assertIn("asyncio.create_task(apply_command_menus(bot))", source)
        self.assertIn("asyncio.create_task(apply_command_menus(dbot))", source)

    def test_menu_refresh_after_manager_and_delivery_bot_changes(self):
        self.assertIn(
            "apply_command_menus(new_bot)",
            inspect.getsource(main_module.reload_delivery_bots),
        )
        for handler in (bot_module.register_manager, bot_module.set_manager):
            self.assertIn(
                "refresh_menus_for_restaurant",
                inspect.getsource(handler),
            )


if __name__ == "__main__":
    unittest.main()
