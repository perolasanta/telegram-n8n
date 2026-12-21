"""Per-role Telegram command menus.

The menus are cosmetic: ``staff_guard`` remains the access check. These pure
builders describe who should *see* which commands; ``apply_command_menus``
(added below in step 2) pushes them to Telegram for every bot token.
"""
from __future__ import annotations

import asyncio
import logging

from aiogram.types import (
    BotCommand,
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeChat,
    BotCommandScopeDefault,
)

from bot import ADMIN_TELEGRAM_ID, call_with_retry_after, delivery_bots, supabase

# Roles used in a menu plan. A "+"-joined role means the union of those roles.
CUSTOMER = "customer"
KITCHEN = "kitchen"
MANAGER = "manager"
ADMIN = "admin"
DISPATCH = "dispatch"  # no commands: the scope is only ever cleared

# Only commands with real handlers in bot.py. Customer commands are the ones
# absent from staff_guard.STAFF_COMMANDS; the rest are staff commands.
CUSTOMER_SPECS = (
    ("start", "Start ordering or reopen the menu"),
    ("cancel", "Cancel the current ordering session"),
    ("history", "See your last five orders"),
    ("status", "Check your active order status"),
    ("cancel_order", "Cancel a pending cash or pay-on-delivery order"),
)

# Handlers: /pending, /board, /menu and /restock resolve the tenant from the
# kitchen chat id; /order resolves from either the kitchen chat or the manager.
KITCHEN_SPECS = (
    ("board", "Refresh the live kitchen order board"),
    ("menu", "Manage menu categories and items"),
    ("order", "Re-post an order ticket by short id"),
    ("pending", "Show the current kitchen queue"),
    ("restock", "Add stock to tracked menu items"),
)

# Handlers: reports look up restaurants by manager_telegram_id; /register_manager
# is the manager registration/status command; /order and /pending are shared
# with the kitchen group.
MANAGER_SPECS = (
    ("daily_report", "Generate today's sales report"),
    ("monthly_report", "Generate the last 30 days sales report"),
    ("order", "Re-post an order ticket by short id"),
    ("pending", "Show the current kitchen queue"),
    ("register_manager", "Check your manager registration"),
    ("weekly_report", "Generate this week's sales report"),
)

# Every one of these handlers checks message.from_user.id against
# ADMIN_TELEGRAM_ID. /set_delivery_fee and /add_zone are admin-only in the
# handlers even though older documentation called them kitchen commands.
ADMIN_SPECS = (
    ("activate", "Activate a restaurant subscription for N days"),
    ("add_zone", "Add a delivery fee zone to a restaurant"),
    ("set_branding", "Set a restaurant's brand colour and logo"),
    ("set_delivery_fee", "Set a restaurant's delivery fee"),
    ("set_manager", "Assign a manager to a restaurant"),
    ("set_pod", "Enable or disable pay on delivery"),
    ("set_whatsapp_addon", "Enable or disable the WhatsApp add-on"),
)

_BUILDERS = {
    CUSTOMER: lambda: _build(CUSTOMER_SPECS),
    KITCHEN: lambda: _build(KITCHEN_SPECS),
    MANAGER: lambda: _build(MANAGER_SPECS),
    ADMIN: lambda: _build(ADMIN_SPECS),
}


def _build(specs) -> list[BotCommand]:
    return [BotCommand(command=name, description=description) for name, description in specs]


def build_customer_commands() -> list[BotCommand]:
    return _build(CUSTOMER_SPECS)


def build_kitchen_commands() -> list[BotCommand]:
    return _build(KITCHEN_SPECS)


def build_manager_commands() -> list[BotCommand]:
    return _build(MANAGER_SPECS)


def build_admin_commands() -> list[BotCommand]:
    return _build(ADMIN_SPECS)


def commands_for_role(role: str) -> list[BotCommand]:
    """Return the union of commands for a role (``"admin+manager"`` included)."""
    parts = role.split("+")
    if not parts or any(part not in _BUILDERS for part in parts):
        raise ValueError(f"unknown role: {role}")
    merged: dict[str, BotCommand] = {}
    for part in parts:
        for command in _BUILDERS[part]():
            merged.setdefault(command.command, command)
    return [merged[name] for name in sorted(merged)]


def clean_id(value):
    """Return a Telegram id as int, or None for null/blank/zero/non-numeric."""
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = int(text)
    except ValueError:
        return None
    return parsed if parsed != 0 else None


def build_menu_plan(restaurants, admin_id=None) -> list[tuple[int, str]]:
    """Build ``(chat_id, role)`` pairs for one bot token.

    ``dispatch`` entries carry no menu: they exist so a stale chat-scoped menu
    can be deleted. Blank/null/zero ids are skipped and duplicate chat ids are
    merged into a single role (a ``+``-joined union where needed).
    """
    roles_by_chat: dict[int, set[str]] = {}
    manager_ids: set[int] = set()
    dispatch_ids: list[int] = []

    for row in restaurants or []:
        if not hasattr(row, "get"):
            continue
        kitchen = clean_id(row.get("kitchen_chat_id"))
        manager = clean_id(row.get("manager_telegram_id"))
        dispatch = clean_id(row.get("dispatch_group_id"))
        if kitchen is not None:
            roles_by_chat.setdefault(kitchen, set()).add(KITCHEN)
        if manager is not None:
            manager_ids.add(manager)
            roles_by_chat.setdefault(manager, set()).add(MANAGER)
        if dispatch is not None and dispatch not in dispatch_ids:
            dispatch_ids.append(dispatch)

    admin = clean_id(admin_id)
    if admin is not None:
        roles = roles_by_chat.setdefault(admin, set())
        roles.add(ADMIN)
        if admin in manager_ids:
            roles.add(MANAGER)

    plan = [
        (chat_id, "+".join(sorted(roles)))
        for chat_id, roles in sorted(roles_by_chat.items())
    ]
    for chat_id in dispatch_ids:
        if chat_id not in roles_by_chat:
            plan.append((chat_id, DISPATCH))
    return plan


# Supabase select used by both the full and the targeted refresh.
RESTAURANT_SELECT = "id, kitchen_chat_id, manager_telegram_id, dispatch_group_id"
_CALL_DELAY_SECONDS = 0.05


async def _safe_call(scope_name, chat_id, make_call, delay):
    """One Telegram call, one WARNING on failure, then a short polite pause."""
    try:
        await call_with_retry_after(make_call)
    except Exception as exc:
        logging.warning(
            "COMMAND_MENUS failed chat_id=%s scope=%s error=%s",
            chat_id, scope_name, type(exc).__name__,
        )
    await asyncio.sleep(delay)


async def _apply_plan(bot, plan, delay):
    """Set the private and per-chat scopes, then clear inherited group menus."""
    await _safe_call(
        "all_private_chats", "-",
        lambda: bot.set_my_commands(
            build_customer_commands(), scope=BotCommandScopeAllPrivateChats()
        ),
        delay,
    )
    await _safe_call(
        "default_clear", "-",
        lambda: bot.delete_my_commands(scope=BotCommandScopeDefault()),
        delay,
    )
    await _safe_call(
        "all_group_chats_clear", "-",
        lambda: bot.delete_my_commands(scope=BotCommandScopeAllGroupChats()),
        delay,
    )
    for chat_id, role in plan:
        if role == DISPATCH:
            await _safe_call(
                "dispatch_clear", chat_id,
                lambda cid=chat_id: bot.delete_my_commands(
                    scope=BotCommandScopeChat(chat_id=cid)
                ),
                delay,
            )
            continue
        try:
            commands = commands_for_role(role)
        except ValueError:
            logging.warning(
                "COMMAND_MENUS failed chat_id=%s scope=%s error=unknown_role",
                chat_id, role,
            )
            continue
        await _safe_call(
            role, chat_id,
            lambda cid=chat_id, cmds=commands: bot.set_my_commands(
                cmds, scope=BotCommandScopeChat(chat_id=cid)
            ),
            delay,
        )


async def apply_command_menus(bot, *, supabase_client=None, admin_id=None, delay=None):
    """Apply every role menu for one bot token. Never raises."""
    try:
        client = supabase_client if supabase_client is not None else supabase
        admin = ADMIN_TELEGRAM_ID if admin_id is None else admin_id
        result = await asyncio.to_thread(
            lambda: client.table("restaurants").select(RESTAURANT_SELECT).execute()
        )
        rows = getattr(result, "data", None) or []
        pause = _CALL_DELAY_SECONDS if delay is None else delay
        await _apply_plan(bot, build_menu_plan(rows, admin), pause)
    except Exception as exc:
        logging.warning("COMMAND_MENUS refresh failed error=%s", type(exc).__name__)


async def refresh_menus_for_restaurant(
    restaurant_id, bots=None, *, supabase_client=None, admin_id=None, delay=None
):
    """Refresh only one tenant's chat scopes, on its bot(s). Never raises."""
    try:
        client = supabase_client if supabase_client is not None else supabase
        admin = ADMIN_TELEGRAM_ID if admin_id is None else admin_id
        result = await asyncio.to_thread(
            lambda: client.table("restaurants")
            .select(RESTAURANT_SELECT).eq("id", restaurant_id).execute()
        )
        rows = getattr(result, "data", None) or []
        plan = build_menu_plan(rows, admin)
        targets = list(bots) if bots is not None else []
        if bots is None:
            from bot import bot as shared_bot

            targets.append(shared_bot)
            delivery_bot = (
                delivery_bots.get(str(restaurant_id))
                or delivery_bots.get(restaurant_id)
            )
            if delivery_bot is not None:
                targets.append(delivery_bot)
        pause = _CALL_DELAY_SECONDS if delay is None else delay
        for target in targets:
            await _apply_plan(target, plan, pause)
    except Exception as exc:
        logging.warning("COMMAND_MENUS targeted refresh failed error=%s", type(exc).__name__)
