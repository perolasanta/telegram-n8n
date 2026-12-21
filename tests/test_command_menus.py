"""Pure command-menu builders and plan tests (no Telegram calls)."""
import unittest

import staff_guard
from command_menus import (
    ADMIN,
    ADMIN_SPECS,
    CUSTOMER,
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


if __name__ == "__main__":
    unittest.main()
