"""Keep staff out of the customer ordering flow.

Staff identities are the Telegram ids stored on ``restaurants`` in
``kitchen_chat_id``, ``manager_telegram_id`` and ``dispatch_group_id`` (across
every tenant). The lookup is cached for 60 seconds and runs off the event loop;
a Supabase failure keeps the last good (possibly empty) cache.

In staff context (any non-private chat, or a private chat from a known staff
user) the middleware silently drops Messages and CallbackQueries unless they
are an explicit staff operation: a staff command, a staff callback, or a
message in a staff FSM state (the restock quantity step).
"""
from __future__ import annotations

import asyncio
import logging
import time

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message

# Exact column names from bot.py / migrations. Do not guess additional ones.
STAFF_ID_COLUMNS = ("kitchen_chat_id", "manager_telegram_id", "dispatch_group_id")
STAFF_ID_SELECT = ", ".join(STAFF_ID_COLUMNS)

CACHE_TTL_SECONDS = 60
_RETRY_AFTER_ERROR_SECONDS = 5

# Commands without the leading slash, lower-case. These are the kitchen,
# dispatch and manager commands plus the admin-only operational commands from
# bot.py. Customer commands (/start, /status, /cancel, /history,
# /cancel_order) are deliberately absent, as is /set_pod's customer opposite.
STAFF_COMMANDS = frozenset({
    "pending",
    "board",
    "order",
    "menu",
    "restock",
    "daily_report",
    "weekly_report",
    "monthly_report",
    "register_manager",
    "set_manager",
    "activate",
    "set_delivery_fee",
    "add_zone",
    "set_pod",
    "set_branding",
    "set_whatsapp_addon",
})

# callback_data prefixes for kitchen, dispatch, rider, manager and menu/
# restock controls. Customer cart/order/payment callbacks are NOT included.
STAFF_CALLBACK_PREFIXES = (
    # kitchen / dispatch / rider order controls
    "confirm_pay_",
    "reject_pay_",
    "preparing_",
    "ready_",
    "dispatch_",
    "delivered_",
    "orderpick_",
    # manager money/refund/review controls
    "psaccept_",
    "psmrefund_",
    "psrefund_",
    "pslaterefund_",
    "pslatedismiss_",
    "psfulfil_",
    "psfullrefund_",
    # restock and kitchen menu management (including menu toggles)
    "rsi_",
    "kmc_",
    "kmt_",
    "kmadm_",
    "kmb_",
    "toggle_mod_opt:",
    "noop",
)

# The only staff FSM state in bot.py: the /restock quantity step lives in
# OrderStates. Customer states are intentionally not listed.
STAFF_STATES = frozenset({"OrderStates:waiting_for_restock_quantity"})


def parse_command(text: str | None) -> str | None:
    """Return the lower-case command name from ``/cmd`` or ``/cmd@botname``."""
    if not text or not text.startswith("/"):
        return None
    first = text.split(maxsplit=1)[0][1:]
    command = first.split("@", 1)[0].lower()
    return command or None


def is_staff_command(text: str | None) -> bool:
    return parse_command(text) in STAFF_COMMANDS


def is_staff_callback(data: str | None) -> bool:
    """True when callback_data belongs to a staff-only control."""
    if not data:
        return False
    return any(data.startswith(prefix) for prefix in STAFF_CALLBACK_PREFIXES)


class _StaffIdCache:
    """60-second TTL cache of all staff ids, safe for concurrent callers."""

    def __init__(self, ttl: float = CACHE_TTL_SECONDS):
        self._ttl = ttl
        self._ids: frozenset[str] = frozenset()
        self._expires_at = 0.0
        self._lock = asyncio.Lock()

    async def ids(self, supabase) -> frozenset[str]:
        now = time.monotonic()
        if now < self._expires_at:
            return self._ids
        async with self._lock:
            now = time.monotonic()
            if now < self._expires_at:
                return self._ids
            try:
                result = await asyncio.to_thread(
                    lambda: supabase.table("restaurants")
                    .select(STAFF_ID_SELECT)
                    .execute()
                )
            except Exception as exc:
                # Keep the stale cache (empty on a first-call failure) and
                # retry after a short pause instead of hammering Supabase.
                self._expires_at = now + _RETRY_AFTER_ERROR_SECONDS
                logging.warning(
                    "Staff id lookup failed (%s); using cached staff ids",
                    type(exc).__name__,
                )
                return self._ids

            ids: set[str] = set()
            for row in getattr(result, "data", None) or []:
                for column in STAFF_ID_COLUMNS:
                    normalized = _normalize_id(row.get(column))
                    if normalized is not None:
                        ids.add(normalized)
            logging.debug("STAFF_GUARD refreshed count=%s", len(ids))
            self._ids = frozenset(ids)
            self._expires_at = time.monotonic() + self._ttl
            return self._ids


_staff_cache = _StaffIdCache()


def _normalize_id(value) -> str | None:
    """Canonical staff id, or None for null/blank/zero placeholders.

    Supabase may return an id as an int or as a (possibly padded) string. An
    unset id can arrive as None, "", whitespace, or 0; none of those may ever
    turn a normal private-chat customer into staff.
    """
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        if int(text) == 0:
            return None
    except ValueError:
        pass
    return text


def _id_matches(value, ids: frozenset[str]) -> bool:
    normalized = _normalize_id(value)
    return normalized is not None and normalized in ids


async def is_staff(supabase, chat_id=None, user_id=None) -> bool:
    """True when either id is configured as staff on any restaurant."""
    ids = await _staff_cache.ids(supabase)
    return _id_matches(chat_id, ids) or _id_matches(user_id, ids)


class StaffGuardMiddleware(BaseMiddleware):
    """Drop staff-context updates that are not explicit staff operations."""

    def __init__(self, supabase):
        self.supabase = supabase

    @staticmethod
    def _chat(event):
        if isinstance(event, Message):
            return event.chat
        if isinstance(event, CallbackQuery):
            return event.message.chat if event.message is not None else None
        return None

    async def _staff_context(self, event, data: dict) -> tuple[bool, str]:
        """Return (in_staff_context, reason) with the precise staff trigger."""
        chat = self._chat(event)
        if chat is not None:
            chat_type = str(getattr(chat, "type", "") or "").lower()
            if chat_type and chat_type != "private":
                # group / supergroup (and any other non-private chat)
                return True, "group_chat"
        user = getattr(event, "from_user", None)
        ids = await _staff_cache.ids(self.supabase)
        user_id = getattr(user, "id", None)
        chat_id = getattr(chat, "id", None)
        # In a private chat chat.id == from_user.id, so check the user first:
        # a match there is a staff *user*, not a staff chat id.
        if _id_matches(user_id, ids):
            return True, "staff_user"
        if _id_matches(chat_id, ids):
            return True, "staff_chat_id"
        return False, ""

    @staticmethod
    async def _message_allowed(event, data: dict) -> bool:
        if is_staff_command(event.text or event.caption):
            return True
        state = data.get("state")
        if state is not None:
            try:
                if await state.get_state() in STAFF_STATES:
                    return True
            except Exception:
                logging.debug("Could not read FSM state in staff guard", exc_info=True)
        return False

    @staticmethod
    def _drop_data(event, kind: str) -> str:
        """Only the command name or callback data - never the message body."""
        if kind == "message":
            text = getattr(event, "text", None) or getattr(event, "caption", None)
            return parse_command(text) or ""
        return str(getattr(event, "data", None) or "")[:40]

    @staticmethod
    def _log_drop(kind: str, event, staff_reason: str, data: str) -> None:
        data = data[:40]
        # The allow-list failure is the most precise reason when there is a
        # command or callback_data to name; otherwise report what made it staff.
        if data:
            reason = "not_allowed_command" if kind == "message" else "not_allowed_callback"
        else:
            reason = staff_reason or (
                "not_allowed_command" if kind == "message" else "not_allowed_callback"
            )
        chat = StaffGuardMiddleware._chat(event)
        user = getattr(event, "from_user", None)
        logging.info(
            "STAFF_GUARD drop kind=%s chat_id=%s chat_type=%s user_id=%s reason=%s data=%s",
            kind,
            getattr(chat, "id", None),
            str(getattr(chat, "type", "") or ""),
            getattr(user, "id", None),
            reason,
            data,
        )

    @staticmethod
    async def _answer_quietly(callback: CallbackQuery) -> None:
        try:
            await callback.answer()  # exactly once, no text: stops the spinner
        except Exception:
            logging.debug("Could not acknowledge dropped staff callback", exc_info=True)

    async def __call__(self, handler, event, data: dict):
        if isinstance(event, (Message, CallbackQuery)):
            in_staff_context, staff_reason = await self._staff_context(event, data)
            if in_staff_context:
                if isinstance(event, Message):
                    if not await self._message_allowed(event, data):
                        self._log_drop("message", event, staff_reason, self._drop_data(event, "message"))
                        return None  # silently dropped: no reply is sent
                elif not is_staff_callback(event.data):
                    self._log_drop("callback", event, staff_reason, self._drop_data(event, "callback"))
                    await self._answer_quietly(event)
                    return None
        return await handler(event, data)
