from aiogram import Bot, Dispatcher, types, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, CallbackQuery
from aiogram.filters import CommandStart, Command, StateFilter
from aiogram.utils.markdown import hbold 
from aiogram.fsm.state import StatesGroup, State
from aiogram.fsm.context import FSMContext
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter, TelegramNetworkError

import logging
import asyncio
import aiohttp
import contextlib
import os
import re
import html
from supabase import Client, create_client
from decimal import Decimal
from dotenv import load_dotenv
import base64
import uuid

#from apscheduler.schedulers.asyncio import AsyncIOScheduler
#from apscheduler.triggers.cron import CronTrigger
from reports import generate_daily_report, generate_weekly_report
import http_clients
from receipt_generator import generate_receipt_pdf
from aiogram.types import FSInputFile
import pytz
from datetime import datetime, timedelta
from paystack_transfer import (
    PaystackAmountMismatch,
    PaystackCharge,
    assert_paystack_amount,
    bold_amount,
    build_order_status_text,
    build_payment_breakdown_text,
    compute_paystack_charge,
    create_transfer_charge,
    insert_payment_with_schema_fallback,
    payment_insert_rows,
    transfer_customer_wording,
)
from staff_guard import StaffGuardMiddleware, is_staff

router = Router()
load_dotenv()

# Initialize scheduler for polling testing only
#scheduler = AsyncIOScheduler(timezone=pytz.timezone('Africa/Lagos'))

# Environment variables
TOKEN = os.getenv("TOKEN")
N8N_WEBHOOK_URL = os.getenv("N8N_WEBHOOK_URL", "https://n8n-atad.onrender.com/webhook/new-order")
N8N_UPDATE_WEBHOOK_URL = os.getenv("N8N_UPDATE_WEBHOOK_URL", "https://n8n-atad.onrender.com/webhook/update-sheet")
SUPABASE_SERVICE_KEY = os.getenv("SUPABASE_SERVICE_KEY")
SUPABASE_URL = os.getenv("SUPABASE_URL")
ADMIN_TELEGRAM_ID = os.getenv("ADMIN_TELEGRAM_ID")
RUSH_HOUR_PENDING_THRESHOLD = int(os.getenv("RUSH_HOUR_PENDING_THRESHOLD", "5"))
HELD_RECEIPT_METHODS = ("Cash Payment", "Pay on Delivery")


def receipt_is_held(payment_method, release):
    return payment_method in HELD_RECEIPT_METHODS and not release

PAYSTACK_SECRET_KEY = os.getenv("PAYSTACK_SECRET_KEY")
PAYSTACK_API_BASE = "https://api.paystack.co"

bot = Bot(token=TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
dp = Dispatcher()
dp.include_router(router)

# Supabase client
supabase: Client = create_client(SUPABASE_URL, SUPABASE_SERVICE_KEY)

# Staff guard: dropped staff messages/callbacks never reach customer handlers.
# The shared bot and every dedicated delivery bot feed this same Dispatcher, so
# one registration covers /webhook and /webhook/delivery/{restaurant_id}.
_staff_guard = StaffGuardMiddleware(supabase)
dp.message.outer_middleware.register(_staff_guard)
dp.callback_query.outer_middleware.register(_staff_guard)


# ========== OPTIONAL-SCHEMA TOLERANCE ==========

_COMMISSION_COLUMN_WARNING_EMITTED = False


async def get_restaurant_commission_percentage(restaurant_id) -> Decimal:
    """Read the optional commission column, defaulting to zero if it is absent.

    Migration 019 can land after the application deploy. Keeping this one
    column out of hot multi-column selects means a missing column only costs
    the commission (which defaults to zero) instead of the whole request.
    """
    global _COMMISSION_COLUMN_WARNING_EMITTED
    try:
        result = supabase.table("restaurants").select(
            "commission_percentage"
        ).eq("id", restaurant_id).limit(1).execute()
        value = result.data[0].get("commission_percentage") if result.data else None
        return Decimal(str(value or 0))
    except Exception:
        if not _COMMISSION_COLUMN_WARNING_EMITTED:
            _COMMISSION_COLUMN_WARNING_EMITTED = True
            logging.warning("commission_percentage column unavailable, defaulting to 0")
        return Decimal(0)


# Columns introduced by the recent additive migrations. Kept in one place so
# the startup probe and the deployment notes cannot drift apart.
RECENT_MIGRATION_COLUMNS = (
    ("restaurants", "last_daily_report_cutoff", "016_Add_Daily_Report_Cutoff.sql"),
    ("payments", "account_number", "017_Add_Paystack_Transfer_Fields.sql"),
    ("payments", "account_name", "017_Add_Paystack_Transfer_Fields.sql"),
    ("payments", "bank_name", "017_Add_Paystack_Transfer_Fields.sql"),
    ("payments", "expires_at", "017_Add_Paystack_Transfer_Fields.sql"),
    ("payments", "channel", "017_Add_Paystack_Transfer_Fields.sql"),
    ("payments", "refund_reference", "017_Add_Paystack_Transfer_Fields.sql"),
    ("payments", "refunded_at", "017_Add_Paystack_Transfer_Fields.sql"),
    ("payments", "charged_amount", "019_Add_Paystack_Charge_Split.sql"),
    ("payments", "order_total", "019_Add_Paystack_Charge_Split.sql"),
    ("payments", "fee", "019_Add_Paystack_Charge_Split.sql"),
    ("payments", "commission", "019_Add_Paystack_Charge_Split.sql"),
    ("restaurants", "commission_percentage", "019_Add_Paystack_Charge_Split.sql"),
)
_SCHEMA_PROBE_TIMEOUT = 5


async def check_recent_migration_columns(db=None) -> list[str]:
    """Probe one recent column at a time; log one warning if any are absent.

    Never raises and never blocks startup: the caller runs this in a background
    task, and the whole scan is capped at a few seconds.
    """
    database = db or supabase
    missing: list[str] = []

    async def probe(table: str, column: str):
        await asyncio.to_thread(
            lambda: database.table(table).select(column).limit(1).execute()
        )

    async def scan():
        for table, column, migration in RECENT_MIGRATION_COLUMNS:
            try:
                await probe(table, column)
            except Exception:
                missing.append(f"{table}.{column} ({migration})")
        return missing

    try:
        await asyncio.wait_for(scan(), timeout=_SCHEMA_PROBE_TIMEOUT)
    except asyncio.TimeoutError:
        missing.append(f"schema probe timed out after {_SCHEMA_PROBE_TIMEOUT}s")
    except Exception as exc:
        missing.append(f"schema probe failed ({type(exc).__name__})")
    if missing:
        logging.warning("Missing recent migration columns: %s", "; ".join(missing))
    return missing


# ========== CALLBACK IDENTITY CHECKS ==========
# One helper shared by the main bot and every restaurant delivery bot. The
# tenant is always resolved from the order/payment the callback refers to;
# neither the callback text nor the chat that received it selects the tenant.

CALLBACK_ROLES = ("kitchen", "manager", "rider", "customer")


def callback_prefix(data: str | None) -> str:
    """Return just the leading callback_data prefix for safe log lines."""
    match = re.match(r"^([A-Za-z]+[-_:]?)", str(data or ""))
    return match.group(1) if match else ""


def _same_identity(left, right) -> bool:
    """Compare Telegram ids as strings so int/str storage differences are safe."""
    return left is not None and right is not None and str(left) == str(right)


def _callback_tenant(context) -> dict:
    """Extract restaurant fields from an order context or a restaurant row."""
    if not isinstance(context, dict):
        return {}
    embedded = context.get("restaurants")
    if isinstance(embedded, list):
        embedded = embedded[0] if embedded else {}
    if isinstance(embedded, dict) and any(
        key in embedded for key in ("kitchen_chat_id", "manager_telegram_id", "dispatch_group_id")
    ):
        return embedded
    return context


async def authorize_callback(callback: CallbackQuery, restaurant, role: str) -> bool:
    """Authorize an order/payment callback by chat or user identity.

    ``restaurant`` is the tenant context resolved from the ORDER or PAYMENT the
    callback refers to: a restaurant id, an order row (with an embedded
    ``restaurants`` object), or a restaurant row. For customer callbacks it must
    carry ``telegram_user_id`` from that order. Nothing is trusted from the
    callback text beyond the order/payment identifier used to load the row.

    Returns True when allowed. On failure it answers with an alert, logs a
    WARNING containing only the user id, chat id, prefix and role, and returns
    False so the caller must change nothing.
    """
    prefix = callback_prefix(getattr(callback, "data", None))
    user_id = getattr(getattr(callback, "from_user", None), "id", None)
    chat_id = getattr(getattr(getattr(callback, "message", None), "chat", None), "id", None)

    if role not in CALLBACK_ROLES:
        allowed = False
    elif role == "customer":
        # The order owner is the only identity that matters; no tenant lookup
        # is needed and no callback-supplied tenant data is trusted.
        allowed = _same_identity(
            user_id, restaurant.get("telegram_user_id") if isinstance(restaurant, dict) else None
        )
    else:
        tenant = _callback_tenant(restaurant)
        if not tenant and restaurant is not None:
            restaurant_id = (
                restaurant.get("restaurant_id") or restaurant.get("id")
                if isinstance(restaurant, dict) else restaurant
            )
            if restaurant_id is not None:
                result = supabase.table("restaurants").select(
                    "id, kitchen_chat_id, manager_telegram_id, dispatch_group_id"
                ).eq("id", restaurant_id).limit(1).execute()
                tenant = result.data[0] if result.data else {}
        manager_id = tenant.get("manager_telegram_id")
        kitchen_chat_id = tenant.get("kitchen_chat_id")
        dispatch_group_id = tenant.get("dispatch_group_id")

        if role == "kitchen":
            allowed = _same_identity(chat_id, kitchen_chat_id) or _same_identity(user_id, manager_id)
        elif role == "manager":
            if manager_id:
                allowed = _same_identity(user_id, manager_id)
            else:
                # Manager-less tenants must not be locked out of refunds: the
                # configured kitchen chat acts as manager, with a loud warning.
                allowed = _same_identity(chat_id, kitchen_chat_id)
                if allowed:
                    logging.warning(
                        "Manager callback allowed from kitchen chat for manager-less restaurant_id=%s prefix=%s user_id=%s chat_id=%s",
                        tenant.get("id"), prefix, user_id, chat_id,
                    )
        elif role == "rider":
            allowed = _same_identity(chat_id, dispatch_group_id)
        else:
            allowed = False

    if allowed:
        return True

    try:
        await callback.answer("Not authorised", show_alert=True)
    except Exception:
        logging.warning("Could not answer unauthorized callback prefix=%s", prefix, exc_info=True)
    logging.warning(
        "Unauthorized callback prefix=%s role=%s user_id=%s chat_id=%s restaurant_id=%s",
        prefix, role, user_id, chat_id,
        (restaurant.get("restaurant_id") or restaurant.get("id")) if isinstance(restaurant, dict) else restaurant,
    )
    return False


async def _callback_order_context(order_id: str) -> dict | None:
    """Load the order (and its tenant fields) referenced by a callback id."""
    result = supabase.table("orders").select(
        "id, restaurant_id, telegram_user_id, "
        "restaurants(id, kitchen_chat_id, manager_telegram_id, dispatch_group_id)"
    ).eq("id", order_id).limit(1).execute()
    return result.data[0] if result.data else None


async def _callback_payment_context(reference: str) -> dict | None:
    """Resolve a Paystack payment reference to its order and tenant."""
    payment = supabase.table("payments").select(
        "order_id, restaurant_id"
    ).eq("paystack_reference", reference).limit(1).execute()
    if not payment.data:
        return None
    row = payment.data[0]
    return await _callback_order_context(row.get("order_id"))


# FSM States
class OrderStates(StatesGroup):
    waiting_for_name = State() #wait for customer name for order
    browsing_category = State()
    waiting_for_quantity = State()
    waiting_for_payment_proof = State()
    waiting_for_address = State()
    waiting_for_restock_quantity = State()

class CompositeOrderStates(StatesGroup):
    walking_groups = State()       # currently stepping through modifier_groups
    entering_quantity = State()    # asking "how many pieces of X?" for allow_quantity options
    confirming_repeat = State()    # same as last time?
    confirming_extras = State()    # one question for all optional groups
    confirming_summary = State()   # add to cart or change



# ========== DELIVERY-ONLY BOT SUPPORT ==========

async def start_delivery_session(message: types.Message, state: FSMContext,
                                  bot: Bot, delivery_restaurant_id: str):
    restaurant = supabase.table("restaurants")\
        .select("id, name, kitchen_chat_id, pickup_enabled")\
        .eq("id", delivery_restaurant_id).execute()

    if not restaurant.data:
        await message.answer("Sorry, this restaurant isn't set up yet.")
        return

    r = restaurant.data[0]

    if not await is_subscription_active(r["id"]):
        await message.answer("⚠️ We're not currently accepting orders. Please check back soon.")
        return

    table = supabase.table("restaurant_tables")\
        .select("id")\
        .eq("restaurant_id", r["id"])\
        .eq("table_number", "EXTERNAL")\
        .eq("is_active", True).execute()
    table_id = table.data[0]["id"] if table.data else None

    await state.update_data(
        restaurant_id=r["id"],
        restaurant_name=r["name"],
        kitchen_chat_id=r["kitchen_chat_id"],
        table_id=table_id,
        table_number=None,
        menu_filter=None,
        cart={}
    )

    if await load_pending_reorder(message, state):
        return

    pickup_enabled = r.get("pickup_enabled", False)

    if pickup_enabled:
        # Show the choice — reuse existing callbacks order_type_delivery / order_type_pickup
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🚗 Delivery", callback_data="order_type_delivery")],
            [InlineKeyboardButton(text="🏃 Pickup", callback_data="order_type_pickup")]
        ])
        await message.answer(
            f"Welcome to <b>{tg_escape(r['name'])}</b>! 👋\n\n"
            f"How would you like to receive your order?",
            reply_markup=keyboard
        )
    else:
        # Delivery only — go straight to address
        await state.update_data(order_type="delivery")
        await message.answer(
            f"Welcome to <b>{tg_escape(r['name'])}</b>! 🛵\n\n"
            f"📍 <b>Enter your delivery address</b>\n\n"
            "Share your location (📎 → Location) or type it, e.g:\n"
            "<i>12 Adeola Street, Minna, Niger State</i>"
        )
        await state.set_state(OrderStates.waiting_for_address)
delivery_bots: dict[str, Bot] = {}


async def load_delivery_bots():
    """Spin up one Bot() per restaurant with a delivery_bot_token set."""
    restaurants = supabase.table("restaurants")\
        .select("id, delivery_bot_token")\
        .not_.is_("delivery_bot_token", "null")\
        .execute()
    for r in restaurants.data or []:
        rid = r["id"]
        if rid not in delivery_bots:
            delivery_bots[rid] = Bot(
                token=r["delivery_bot_token"],
                default=DefaultBotProperties(parse_mode="HTML")
            )
    return delivery_bots


# ========== HELPER FUNCTIONS ==========

def tg_escape(value) -> str:
    """Escape user-supplied data in Telegram messages rendered as HTML.

    Formatting tags are written by the caller; only interpolated data goes
    through this helper. ``quote=False`` keeps ordinary quotes readable in
    customer-facing text while neutralising <, > and &.
    """
    return html.escape(str(value if value is not None else ""), quote=False)


def format_delivery_coordinates(lat: float, lon: float) -> str:
    """Build a readable fallback address from shared coordinates."""
    return f"Shared location: {lat:.6f}, {lon:.6f}"


def format_maps_link(lat: float, lon: float) -> str:
    """Build a tappable Google Maps link from raw coordinates for dispatch/kitchen use."""
    return f"https://maps.google.com/?q={lat},{lon}"


async def reverse_geocode(lat: float, lon: float) -> str | None:
    """Resolve coordinates to a human-readable address via Nominatim.

    Shared by both the Telegram and WhatsApp location flows so reverse-geocoding
    behavior never diverges between channels. Returns None on any failure; callers
    are responsible for falling back to raw coordinates.
    """
    try:
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(
                "https://nominatim.openstreetmap.org/reverse",
                params={"lat": lat, "lon": lon, "format": "json"},
                headers={"User-Agent": "ChowlinBot/1.0"}
            ) as resp:
                resp.raise_for_status()
                data = await resp.json()
        return data.get("display_name") or None
    except Exception as e:
        logging.warning("Reverse geocoding failed for %s,%s: %s", lat, lon, e)
        return None

async def get_restaurant_by_kitchen_chat(chat_id: int):
    response = supabase.table("restaurants")\
        .select("id, name, kitchen_chat_id")\
        .eq("kitchen_chat_id", chat_id)\
        .execute()
    return response.data[0] if response.data else None


def format_inventory_line(item: dict) -> str:
    count = int(item.get("inventory_count") or 0)
    threshold = int(item.get("restock_threshold") or 0)
    name = tg_escape(item["name"])
    if count <= 0:
        return f"• {name} — 0 portions (unavailable)"
    if count <= threshold:
        return f"• {name} — {count} portions ⚠️ Low"
    return f"• {name} — {count} portions"


async def get_tracked_inventory_items(restaurant_id: str):
    response = supabase.table("menu_items")\
        .select("id, name, inventory_count, restock_threshold, is_available")\
        .eq("restaurant_id", restaurant_id)\
        .eq("track_inventory", True)\
        .order("name")\
        .execute()
    return response.data or []


async def validate_cart_inventory(cart: dict, restaurant_id: str):
    shortages = []
    for cart_key, cart_item in cart.items():
        real_menu_item_id = cart_item.get("menu_item_id", cart_key)
        item = supabase.table("menu_items")\
            .select("name, inventory_count, track_inventory")\
            .eq("id", real_menu_item_id)\
            .eq("restaurant_id", restaurant_id)\
            .execute()
        if not item.data:
            continue
        item_data = item.data[0]
        if not item_data.get("track_inventory"):
            continue
        available = int(item_data.get("inventory_count") or 0)
        requested = int(cart_item.get("qty") or 0)
        if requested > available:
            shortages.append({
                "name": item_data["name"],
                "requested": requested,
                "available": available,
            })
    return shortages


async def get_delivery_fee(restaurant_id: str, state: FSMContext) -> tuple[float, str | None]:
    """Return the active delivery fee for the current restaurant and order context."""
    if not restaurant_id:
        return 0, None

    restaurant = supabase.table("restaurants")\
        .select("delivery_fee_type, delivery_fee_flat")\
        .eq("id", restaurant_id)\
        .execute()
    if not restaurant.data:
        return 0, None

    r = restaurant.data[0]
    fee_type = r.get("delivery_fee_type", "none")

    if fee_type == "flat":
        return float(r.get("delivery_fee_flat") or 0), None

    if fee_type == "zone":
        data = await state.get_data()
        zone_fee = data.get("delivery_zone_fee", 0)
        zone_name = data.get("delivery_zone_name")
        return float(zone_fee), zone_name

    return 0, None


async def show_delivery_zones(message: types.Message, state: FSMContext):
    """Show a zone picker for delivery orders when the restaurant uses zone pricing."""
    data = await state.get_data()
    restaurant_id = data.get("restaurant_id")

    zones = supabase.table("delivery_zones")\
        .select("id, zone_name, fee")\
        .eq("restaurant_id", restaurant_id)\
        .eq("is_active", True)\
        .order("display_order")\
        .execute()

    if not zones.data:
        await state.update_data(delivery_zone_fee=0, delivery_zone_name=None)
        await show_menu_categories(message, state)
        return

    keyboard = InlineKeyboardBuilder()
    for zone in zones.data:
        label = f"{zone['zone_name']} — ₦{float(zone['fee']):,.0f}"
        keyboard.add(InlineKeyboardButton(
            text=label,
            callback_data=f"zone_{zone['id']}"
        ))
    keyboard.adjust(1)

    await message.answer(
        "📍 <b>Select your delivery zone</b>\n\n"
        "Choose the area closest to your delivery address:",
        reply_markup=keyboard.as_markup()
    )


# ---------------------------------------------------------------------
# Entry point: called when customer selects a menu_item with item_type = 'composite'
# instead of going straight to "enter quantity" like a simple item does.
# ---------------------------------------------------------------------
async def start_composite_item(callback: CallbackQuery, state: FSMContext, menu_item_id: str):
    data = await state.get_data()
    try:
        groups = await tg_fetch_groups(menu_item_id, data.get("restaurant_id"))
    except Exception as exc:
        logging.error(
            "Composite group fetch failed item_id=%s restaurant_id=%s error=%s",
            menu_item_id, data.get("restaurant_id"), type(exc).__name__,
        )
        await callback.message.edit_text(COMPOSITE_LOAD_ERROR, parse_mode="HTML")
        await callback.answer()
        return
    menu_item = (
        supabase.table("menu_items").select("id, name, price, is_available")
        .eq("id", menu_item_id).eq("restaurant_id", data.get("restaurant_id"))
        .execute().data
    )
    if groups and menu_item and not menu_item[0].get("is_available"):
        await callback.message.edit_text("This item cannot be ordered right now.")
        await callback.answer()
        return
    missing = next(
        (group for group in groups
         if int(group.get("min_select") or 0) > 0 and not tg_available_options(group)),
        None,
    )
    if missing:
        await callback.message.edit_text(
            f"{tg_escape((menu_item or [{}])[0].get('name', 'This item'))} cannot be ordered right now "
            "because a required option is unavailable. Please start again."
        )
        await callback.answer()
        return

    selections, auto_groups, required_walk = {}, [], []
    for group in groups:
        forced = tg_forced_picks(group)
        if forced is not None:
            selections[group["id"]] = forced
            auto_groups.append(group["id"])
        elif int(group.get("min_select") or 0) > 0:
            required_walk.append(group["id"])
    optional = [group["id"] for group in groups if int(group.get("min_select") or 0) == 0]
    walk_ids = required_walk + optional
    await state.update_data(
        menu_item_id=menu_item_id,
        menu_item=menu_item[0] if menu_item else {"id": menu_item_id, "name": "Item", "price": 0},
        groups=groups, walk_ids=walk_ids, required_walk_count=len(required_walk),
        auto_groups=auto_groups, group_index=0, selections=selections,
        extras_asked=False, repeat_selections=None, preview_line=None,
    )

    try:
        previous, unavailable = await tg_find_previous_modifiers(
            callback.from_user.id, data.get("restaurant_id"), menu_item_id, groups
        )
    except Exception as exc:
        # A failed "same as last time" lookup must never block customising.
        logging.error(
            "Composite previous-choice lookup failed item_id=%s restaurant_id=%s error=%s",
            menu_item_id, data.get("restaurant_id"), type(exc).__name__,
        )
        previous, unavailable = None, []
    if previous:
        await state.update_data(repeat_selections=previous)
        await state.set_state(CompositeOrderStates.confirming_repeat)
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Same as last time", callback_data="crepeat_same")],
            [InlineKeyboardButton(text="Customise", callback_data="crepeat_custom")],
        ])
        await callback.message.edit_text(
            f"Same as last time?\n{tg_escape(tg_describe_selections(previous))}",
            reply_markup=kb, parse_mode="HTML",
        )
        await callback.answer()
        return
    if unavailable:
        await state.update_data(
            modifier_note=f"Not available any more: {tg_escape(', '.join(unavailable))}. Please customise."
        )
    await state.set_state(CompositeOrderStates.walking_groups)
    await show_current_group(callback, state)


COMPOSITE_LOAD_ERROR = (
    "Something went wrong loading this item. Please try again or pick another item."
)


def tg_available_options(group: dict) -> list[dict]:
    return [option for option in (group.get("modifier_options") or []) if option.get("is_available")]


def tg_modifier_pick(option: dict, quantity: int = 1) -> dict:
    return {
        "option_id": option.get("id"),
        "name": option.get("name", "Option"),
        "price_delta": float(Decimal(str(option.get("price_delta") or 0))),
        "quantity": int(quantity),
    }


def tg_forced_picks(group: dict) -> list[dict] | None:
    minimum = int(group.get("min_select") or 0)
    options = tg_available_options(group)
    if minimum > 0 and len(options) == minimum:
        return [tg_modifier_pick(option) for option in options]
    return None


def tg_describe_selections(selections: dict) -> str:
    parts = []
    for picks in (selections or {}).values():
        for pick in picks:
            name = str(pick.get("name", "Option"))[:60]
            quantity = int(pick.get("quantity") or 1)
            parts.append(f"{name} x{quantity}" if quantity > 1 else name)
    return ", ".join(parts[:12]) or "no extra choices"


async def tg_find_previous_modifiers(user_id, restaurant_id, menu_item_id, groups):
    """One bounded, tenant-scoped query for this customer's last choices."""
    result = supabase.table("orders").select(
        "id, order_items(menu_item_id, order_item_modifiers("
        "modifier_option_id, quantity, modifier_options(id, name, price_delta, is_available)))"
    ).eq("restaurant_id", restaurant_id).eq(
        "telegram_user_id", user_id
    ).eq("order_channel", "telegram").order("created_at", desc=True).limit(20).execute()
    for order in result.data or []:
        for item in order.get("order_items") or []:
            if item.get("menu_item_id") != menu_item_id:
                continue
            saved = item.get("order_item_modifiers") or []
            if not saved:
                continue
            selections: dict = {}
            unavailable = []
            for row in saved:
                option = row.get("modifier_options") or {}
                if isinstance(option, list):
                    option = option[0] if option else {}
                if not isinstance(option, dict):
                    continue
                group_id = next(
                    (group.get("id") for group in groups
                     if any(o.get("id") == option.get("id") for o in group.get("modifier_options") or [])),
                    None,
                )
                if not option.get("is_available") or not group_id:
                    unavailable.append(str(option.get("name") or "An option"))
                    continue
                selections.setdefault(group_id, []).append(
                    tg_modifier_pick(option, row.get("quantity") or 1)
                )
            if unavailable:
                return None, unavailable
            if selections:
                return selections, []
    return None, []


def tg_composite_summary(item_name: str, quantity: int, selections: dict, base_price) -> tuple[str, float]:
    line_total, parts = compute_composite_totals(base_price, selections)
    extra = line_total - float(Decimal(str(base_price or 0)))
    text = (
        f"<b>{tg_escape(item_name)}</b> x{quantity}\n"
        + "\n".join(f"- {tg_escape(part)}" for part in parts[:8])
        + f"\nExtra cost: ₦{extra:,.0f}\nLine total: ₦{line_total * quantity:,.0f}"
    )
    if quantity > 1:
        text += "\nThese choices will be used for all units of this item."
    return text[:1024], line_total


def tg_composite_instruction(group: dict) -> str:
    """Short, HTML-safe instruction line using the group's own limits."""
    name = tg_escape(str(group.get("name") or "this group"))
    minimum = int(group.get("min_select") or 0)
    maximum = group.get("max_select")
    maximum = int(maximum) if maximum is not None else None
    if maximum == 1 or (group.get("selection_mode") == "single" and minimum <= 1):
        return f"Choose 1 for {name}" if minimum == 1 else f"Choose up to 1 {name}"
    if maximum is not None:
        if minimum:
            return f"Choose {minimum} to {maximum} for {name}"
        return f"Choose up to {maximum} {name}"
    if minimum:
        return f"Choose {minimum} for {name}"
    return f"Choose any {name}"


def build_group_prompt(group: dict, *, group_index: int = 0, total_groups: int = 1,
                       done_allowed: bool = True, selections: dict | None = None) -> tuple[str, InlineKeyboardMarkup]:
    options = tg_available_options(group)
    kb = InlineKeyboardMarkup(inline_keyboard=[])
    for opt in options:
        label = opt["name"]
        if opt["price_delta"] > 0:
            label += f" (+₦{opt['price_delta']:,.0f})"
        kb.inline_keyboard.append([
            InlineKeyboardButton(text=label[:64], callback_data=f"mod_pick:{opt['id']}")
        ])
    if int(group.get("min_select") or 0) == 0:
        kb.inline_keyboard.append([InlineKeyboardButton(text="⏭ Skip", callback_data="mod_skip")])
    if group.get("selection_mode") == "multi" and done_allowed:
        kb.inline_keyboard.append([InlineKeyboardButton(text="✅ Done with this", callback_data="mod_group_done")])
    if group_index > 0:
        kb.inline_keyboard.append([InlineKeyboardButton(text="⬅ Back", callback_data="mod_back")])
    text = f"<b>{tg_composite_instruction(group)}</b>"
    if total_groups and total_groups > 0:
        text += f"\nStep {group_index + 1} of {total_groups}"
    chosen = tg_describe_selections(selections or {})
    if chosen != "no extra choices":
        text += f"\nSo far: {tg_escape(chosen)}"
    return text[:1024], kb


def compute_composite_totals(base_price, selections: dict) -> tuple[float, list[str]]:
    line_total = float(base_price)
    summary_parts = []
    for picks in selections.values():
        names = []
        for pick in picks:
            quantity = int(pick.get("quantity") or 0)
            line_total += float(pick.get("price_delta") or 0) * quantity
            name = pick.get("name", "")
            names.append(f"{name} x{quantity}" if quantity > 1 else name)
        summary_parts.append(", ".join(names))
    return line_total, summary_parts


def build_composite_cart_line(menu_item: dict, selections: dict) -> tuple[str, dict, str]:
    line_total, summary_parts = compute_composite_totals(menu_item.get("price"), selections)
    name = menu_item["name"]
    cart_key = f"{menu_item['id']}_{uuid.uuid4().hex[:8]}"
    line = {
        "name": name,
        "price": line_total,
        "qty": 1,
        "modifiers": selections,
        "menu_item_id": menu_item["id"],
    }
    summary_text = f"{tg_escape(name)} — {' + '.join(tg_escape(part) for part in summary_parts)} — ₦{line_total:,.0f}"
    return cart_key, line, summary_text


async def tg_fetch_groups(menu_item_id, restaurant_id):
    """Fetch groups for one item; modifier_groups has no restaurant_id column.

    Tenant scope comes from the parent menu_items row. Options are fetched by
    their own group_id, never with a restaurant filter.
    """
    owner = supabase.table("menu_items").select("id").eq(
        "id", menu_item_id
    ).eq("restaurant_id", restaurant_id).execute()
    if not owner.data:
        return []
    groups = (
        supabase.table("modifier_groups")
        .select("*")
        .eq("menu_item_id", menu_item_id)
        .eq("is_active", True)
        .order("display_order")
        .execute().data
    ) or []
    group_ids = [group.get("id") for group in groups if group.get("id")]
    options_by_group: dict = {}
    if group_ids:
        options = supabase.table("modifier_options").select("*").in_(
            "group_id", group_ids
        ).execute().data or []
        for option in options:
            options_by_group.setdefault(option.get("group_id"), []).append(option)
    for group in groups:
        group["modifier_options"] = sorted(
            options_by_group.get(group.get("id")) or [],
            key=lambda option: option.get("display_order") or 0,
        )
    return groups


async def prepare_composite_prompt(state: FSMContext):
    """Re-fetch groups and decide what to show next."""
    data = await state.get_data()
    try:
        groups = await tg_fetch_groups(data.get("menu_item_id"), data.get("restaurant_id"))
    except Exception as exc:
        logging.error(
            "Composite group fetch failed item_id=%s restaurant_id=%s error=%s",
            data.get("menu_item_id"), data.get("restaurant_id"), type(exc).__name__,
        )
        return "error", None, None
    await state.update_data(groups=groups)
    by_id = {group.get("id"): group for group in groups}
    walk_ids = data.get("walk_ids") or [group.get("id") for group in groups]
    index = int(data.get("group_index") or 0)
    if index >= len(walk_ids):
        return "summary", None, None
    group = by_id.get(walk_ids[index])
    if not group:
        await state.update_data(group_index=index + 1)
        return "repeat", None, None
    selections = data.get("selections") or {}
    if int(group.get("min_select") or 0) == 0 and index >= int(data.get("required_walk_count") or 0) and not data.get("extras_asked"):
        return "extras", group, None
    forced = tg_forced_picks(group)
    if forced is not None and not selections.get(group["id"]):
        selections[group["id"]] = forced
        await state.update_data(
            selections=selections,
            auto_groups=list(data.get("auto_groups") or []) + [group["id"]],
            group_index=index + 1,
            modifier_note="Required option added automatically.",
        )
        return "repeat", None, None
    text, kb = build_group_prompt(
        group, group_index=index, total_groups=len(walk_ids),
        done_allowed=len(selections.get(group["id"]) or []) >= int(group.get("min_select") or 0),
        selections=selections,
    )
    note = data.get("modifier_note")
    if note:
        text = tg_escape(note) + "\n" + text
        await state.update_data(modifier_note=None)
    return "group", text, kb


async def show_current_group(callback: CallbackQuery, state: FSMContext):
    action, text, kb = await prepare_composite_prompt(state)
    if action == "error":
        await callback.message.edit_text(COMPOSITE_LOAD_ERROR, parse_mode="HTML")
        await callback.answer()
        return
    if action == "summary":
        return await show_composite_summary(callback.message, state)
    if action == "extras":
        await state.set_state(CompositeOrderStates.confirming_extras)
        data = await state.get_data()
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Yes, add extras", callback_data="cextras_yes")],
            [InlineKeyboardButton(text="No thanks", callback_data="cextras_no")],
        ])
        await callback.message.edit_text(
            f"Add extras for {tg_escape((data.get('menu_item') or {}).get('name', 'this item'))}?",
            reply_markup=kb, parse_mode="HTML",
        )
        await callback.answer()
        return
    if action == "repeat":
        return await show_current_group(callback, state)
    await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")


async def show_current_group_via_message(message: types.Message, state: FSMContext):
    action, text, kb = await prepare_composite_prompt(state)
    if action == "error":
        await message.answer(COMPOSITE_LOAD_ERROR, parse_mode="HTML")
        return
    if action == "summary":
        return await show_composite_summary(message, state)
    if action == "extras":
        await state.set_state(CompositeOrderStates.confirming_extras)
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Yes, add extras", callback_data="cextras_yes")],
            [InlineKeyboardButton(text="No thanks", callback_data="cextras_no")],
        ])
        await message.answer("Add extras?", reply_markup=kb, parse_mode="HTML")
        return
    if action == "repeat":
        return await show_current_group_via_message(message, state)
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


async def show_composite_summary(target, state: FSMContext):
    data = await state.get_data()
    item = data.get("menu_item") or {}
    quantity = max(1, int(data.get("pending_qty") or 1))
    text, line_total = tg_composite_summary(
        item.get("name", "Item"), quantity, data.get("selections") or {}, item.get("price")
    )
    preview_key, preview_line, _summary = build_composite_cart_line(
        {**item, "price": line_total}, data.get("selections") or {}
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Add to cart", callback_data="cadd")],
        [InlineKeyboardButton(text="Change", callback_data="cchange")],
    ])
    await state.update_data(
        preview_line=preview_line, preview_key=preview_key, preview_qty=quantity
    )
    await state.set_state(CompositeOrderStates.confirming_summary)
    if hasattr(target, "edit_text"):
        await target.edit_text(text, reply_markup=kb, parse_mode="HTML")
    else:
        await target.answer(text, reply_markup=kb, parse_mode="HTML")

@dp.callback_query(CompositeOrderStates.walking_groups, F.data.startswith("mod_pick:"))
async def on_option_picked(callback: CallbackQuery, state: FSMContext):
    option_id = callback.data.split(":", 1)[1]
    data = await state.get_data()
    groups = data.get("groups") or []
    by_id = {group.get("id"): group for group in groups}
    walk_ids = data.get("walk_ids") or [group.get("id") for group in groups]
    index = int(data.get("group_index") or 0)
    group = by_id.get(walk_ids[index]) if index < len(walk_ids) else None
    option = next(
        (o for o in (group or {}).get("modifier_options", []) if o.get("id") == option_id),
        None,
    )
    if not group or not option or not option.get("is_available"):
        await callback.answer("Please choose an option from the current list.", show_alert=True)
        return

    if group["allow_quantity"]:
        await state.update_data(pending_option=option)
        await state.set_state(CompositeOrderStates.entering_quantity)

        kb = InlineKeyboardMarkup(inline_keyboard=[])
        number_row = [
            InlineKeyboardButton(text=str(i), callback_data=f"modqty_{i}")
            for i in range(1, 6)
        ]
        kb.inline_keyboard.append(number_row)
        kb.inline_keyboard.append([InlineKeyboardButton(text="Custom", callback_data="modqty_custom")])

        unit = option['unit_label'] or 'unit'
        await callback.message.edit_text(
            f"How many {tg_escape(option['name'])} ({tg_escape(unit)})?",
            reply_markup=kb
        )
        return

    selections = data["selections"]
    selections.setdefault(group["id"], []).append({
        "option_id": option["id"],
        "name": option["name"],
        "price_delta": option["price_delta"],
        "quantity": 1,
    })
    await state.update_data(selections=selections)

    if group["selection_mode"] == "single":
        # single-select groups auto-advance after one pick
        await advance_to_next_group(callback, state)
    else:
        await show_current_group(callback, state)  # stay, let them pick more or hit Done

@dp.callback_query(CompositeOrderStates.entering_quantity, F.data.startswith("modqty_"))
async def on_modifier_quantity_button(callback: CallbackQuery, state: FSMContext):
    value = callback.data.replace("modqty_", "")

    if value == "custom":
        await callback.message.edit_text("Please type the quantity:")
        await callback.answer()
        return

    qty = int(value)
    data = await state.get_data()
    option = data["pending_option"]
    groups = data.get("groups") or []
    by_id = {group.get("id"): group for group in groups}
    walk_ids = data.get("walk_ids") or [group.get("id") for group in groups]
    index = int(data.get("group_index") or 0)
    group = by_id.get(walk_ids[index]) if index < len(walk_ids) else None
    if not group or not option:
        await callback.answer("Please start again.", show_alert=True)
        return

    selections = data["selections"]
    selections.setdefault(group["id"], []).append({
        "option_id": option["id"],
        "name": option["name"],
        "price_delta": option["price_delta"],
        "quantity": qty,
    })
    await state.update_data(selections=selections, pending_option=None)
    await state.set_state(CompositeOrderStates.walking_groups)

    await show_current_group(callback, state)
    await callback.answer()


@dp.message(CompositeOrderStates.entering_quantity)
async def on_quantity_entered(message, state: FSMContext):
    if not message.text.isdigit() or int(message.text) < 1:
        return await message.answer("Please enter a valid number, e.g. 3")

    qty = int(message.text)
    data = await state.get_data()
    option = data["pending_option"]
    groups = data.get("groups") or []
    by_id = {group.get("id"): group for group in groups}
    walk_ids = data.get("walk_ids") or [group.get("id") for group in groups]
    index = int(data.get("group_index") or 0)
    group = by_id.get(walk_ids[index]) if index < len(walk_ids) else None
    if not group or not option:
        await message.answer("Please start again.")
        return

    selections = data["selections"]
    selections.setdefault(group["id"], []).append({
        "option_id": option["id"],
        "name": option["name"],
        "price_delta": option["price_delta"],
        "quantity": qty,
    })
    await state.update_data(selections=selections, pending_option=None)
    await state.set_state(CompositeOrderStates.walking_groups)

    # after quantity entry, re-show group (multi) so they can add another
    # protein type, or advance automatically for single-select groups
    
    await show_current_group_via_message(message, state)


@dp.callback_query(CompositeOrderStates.walking_groups, F.data == "mod_skip")
async def on_skip(callback: CallbackQuery, state: FSMContext):
    await advance_to_next_group(callback, state)


@dp.callback_query(CompositeOrderStates.walking_groups, F.data == "mod_group_done")
async def on_group_done(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    groups = data.get("groups") or []
    by_id = {group.get("id"): group for group in groups}
    walk_ids = data.get("walk_ids") or [group.get("id") for group in groups]
    index = int(data.get("group_index") or 0)
    group = by_id.get(walk_ids[index]) if index < len(walk_ids) else None
    if not group:
        await callback.answer("Please start again.", show_alert=True)
        return
    picked = (data.get("selections") or {}).get(group["id"], [])

    if len(picked) < int(group.get("min_select") or 0):
        return await callback.answer(
            f"Please pick at least {group['min_select']} option(s).", show_alert=True
        )

    await advance_to_next_group(callback, state)


async def advance_to_next_group(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    await state.update_data(group_index=data["group_index"] + 1)
    await show_current_group(callback, state)


async def finalize_composite_selection(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    menu_item = (
        supabase.table("menu_items").select("*").eq("id", data["menu_item_id"]).single().execute().data
    )

    cart_key, cart_line, summary_text = build_composite_cart_line(menu_item, data["selections"])

    # Add to cart in FSM data (same place your existing simple-item flow stores cart items)
    data = await state.get_data()
    cart = data.get("cart", {})
    cart[cart_key] = cart_line
    await state.update_data(cart=cart)

    await callback.message.edit_text(f"Added to cart:\n{summary_text}")
    # -> hand off to your existing "review cart" step here
    await state.set_state(None)
    await show_menu_categories(callback.message, state)

async def finalize_composite_selection_via_message(message: types.Message, state: FSMContext):
    data = await state.get_data()
    menu_item = supabase.table("menu_items").select("*").eq("id", data["menu_item_id"]).single().execute().data

    cart_key, cart_line, summary_text = build_composite_cart_line(menu_item, data["selections"])

    cart = data.get("cart", {})
    cart[cart_key] = cart_line
    await state.update_data(cart=cart)
    await message.answer(f"Added to cart:\n{summary_text}")
    await state.set_state(None)
    await show_menu_categories(message, state)


@dp.callback_query(CompositeOrderStates.walking_groups, F.data == "mod_back")
async def on_group_back(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    await state.update_data(group_index=max(0, int(data.get("group_index") or 0) - 1))
    await show_current_group(callback, state)
    await callback.answer()


@dp.callback_query(CompositeOrderStates.confirming_repeat, F.data.startswith("crepeat_"))
async def on_repeat_reply(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    choice = callback.data.partition("_")[2]
    if choice == "same" and data.get("repeat_selections"):
        await state.update_data(
            selections=data["repeat_selections"], repeat_selections=None
        )
        await state.set_state(CompositeOrderStates.walking_groups)
        await show_composite_summary(callback.message, state)
    else:
        await state.update_data(repeat_selections=None)
        await state.set_state(CompositeOrderStates.walking_groups)
        await show_current_group(callback, state)
    await callback.answer()


@dp.callback_query(CompositeOrderStates.confirming_extras, F.data.startswith("cextras_"))
async def on_extras_reply(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if callback.data == "cextras_no":
        await state.update_data(
            extras_asked=True, group_index=len(data.get("walk_ids") or [])
        )
    else:
        await state.update_data(extras_asked=True)
    await state.set_state(CompositeOrderStates.walking_groups)
    await show_current_group(callback, state)
    await callback.answer()


@dp.callback_query(CompositeOrderStates.confirming_summary, F.data == "cchange")
async def on_summary_change(callback: CallbackQuery, state: FSMContext):
    await state.update_data(
        group_index=0, extras_asked=False, auto_groups=[], selections={},
        preview_line=None, preview_key=None,
    )
    await state.set_state(CompositeOrderStates.walking_groups)
    await show_current_group(callback, state)
    await callback.answer()


@dp.callback_query(CompositeOrderStates.confirming_summary, F.data == "cadd")
async def on_summary_add(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    cart = dict(data.get("cart") or {})
    preview_key = data.get("preview_key")
    preview_line = data.get("preview_line") or {}
    quantity = max(1, int(data.get("preview_qty") or 1))
    if preview_key and preview_line:
        cart[preview_key] = preview_line
        for _ in range(quantity - 1):
            extra_key = f"{preview_line.get('menu_item_id', 'item')}_{uuid.uuid4().hex[:8]}"
            cart[extra_key] = {**preview_line, "qty": 1}
    await state.update_data(
        cart=cart, preview_line=None, preview_key=None, selections={}, extras_asked=False
    )
    await state.set_state(None)
    await callback.message.edit_text("Added to cart.")
    await show_menu_categories(callback.message, state)
    await callback.answer()


@dp.callback_query(F.data.startswith("mod_") | F.data.startswith("modqty_"))
async def on_stale_modifier_button(callback: CallbackQuery, state: FSMContext):
    """Old buttons from an earlier build fail gracefully instead of hanging."""
    with contextlib.suppress(Exception):
        await callback.message.edit_text("That selection has expired. Please start again.")
    await callback.answer("Please start again.", show_alert=True)

@dp.callback_query(F.data.startswith("zone_"))
async def handle_zone_selection(callback_query: types.CallbackQuery, state: FSMContext):
    zone_id = callback_query.data.replace("zone_", "")

    zone = supabase.table("delivery_zones")\
        .select("zone_name, fee")\
        .eq("id", zone_id)\
        .execute()

    if not zone.data:
        await callback_query.answer("Zone not found, please try again.")
        return

    z = zone.data[0]
    await state.update_data(
        delivery_zone_fee=float(z["fee"]),
        delivery_zone_name=z["zone_name"]
    )
    await callback_query.message.answer(
        f"✅ Zone selected: <b>{tg_escape(z['zone_name'])}</b>\n"
        f"🚚 Delivery fee: <b>₦{float(z['fee']):,.0f}</b>"
    )
    await show_menu_categories(callback_query.message, state)
    await callback_query.answer()


async def proceed_after_address(message: types.Message, state: FSMContext):
    """Route the customer to the right next step after address confirmation."""
    data = await state.get_data()
    restaurant_id = data.get("restaurant_id")

    if not restaurant_id:
        await show_menu_categories(message, state)
        return

    restaurant = supabase.table("restaurants")\
        .select("delivery_fee_type, delivery_fee_flat")\
        .eq("id", restaurant_id)\
        .execute()
    fee_type = restaurant.data[0].get("delivery_fee_type", "none") if restaurant.data else "none"

    if fee_type == "zone":
        await show_delivery_zones(message, state)
        return

    if fee_type == "flat":
        flat_fee = float(restaurant.data[0].get("delivery_fee_flat") or 0) if restaurant.data else 0
        await state.update_data(delivery_zone_fee=flat_fee, delivery_zone_name=None)
        if flat_fee > 0:
            await message.answer(f"🚚 Delivery fee: <b>₦{flat_fee:,.0f}</b>")
    else:
        await state.update_data(delivery_zone_fee=0, delivery_zone_name=None)

    await show_menu_categories(message, state)


async def send_restock_alert(bot: Bot, restaurant_id: str, kitchen_chat_id: int | None, low_stock_items: list[dict]):
    if not low_stock_items:
        return

    # Same reasoning as send_order_to_kitchen — resolve the correct bot
    # instance for this restaurant before messaging its kitchen group.
    bot = delivery_bots.get(restaurant_id, bot)
    lines = []
    for item in low_stock_items:
        count = int(item.get("inventory_count") or 0)
        threshold = int(item.get("restock_threshold") or 0)
        if count <= threshold:
            lines.append(f"• {tg_escape(item['name'])} — {count} portions remaining")

    if not lines:
        return

    restaurant = supabase.table("restaurants")\
        .select("name, manager_telegram_id")\
        .eq("id", restaurant_id)\
        .execute()
    restaurant_data = restaurant.data[0] if restaurant.data else {}
    restaurant_name = restaurant_data.get("name", "Restaurant")
    manager_telegram_id = restaurant_data.get("manager_telegram_id")

    if kitchen_chat_id:
        try:
            await bot.send_message(
                kitchen_chat_id,
                "⚠️ <b>Restock Alert</b>\n\n" + "\n".join(lines) + "\n\nUse /restock to update stock."
            )
        except Exception as e:
            print(f"Failed to send restock alert to kitchen: {e}")

    if manager_telegram_id:
        manager_footer = "Kitchen has been notified." if kitchen_chat_id else "No kitchen group is configured for this restaurant."
        try:
            await bot.send_message(
                int(manager_telegram_id),
                f"⚠️ <b>Low Stock — {tg_escape(restaurant_name)}</b>\n\n"
                + "\n".join(lines)
                + f"\n\n{manager_footer}"
            )
        except Exception as e:
            print(f"Failed to send low stock alert to manager: {e}")


async def deduct_inventory_for_order(order_id: str):
    response = supabase.rpc("deduct_order_inventory", {"p_order_id": order_id}).execute()
    items = response.data or []
    # Inventory RPC returns changed item rows in current deployments.  Syncing is
    # deliberately best-effort: checkout/kitchen actions must never wait on Meta.
    try:
        from whatsapp import sync_catalog_item_availability
        for item in items:
            if item.get("id") and int(item.get("inventory_count") or 0) <= 0:
                await sync_catalog_item_availability(item["id"], False, supabase,
                    restaurant_id=item.get("restaurant_id"))
    except Exception:
        logging.exception("Catalog sync after inventory deduction failed for order %s", order_id)
    return items


async def restore_inventory_for_order(order_id: str):
    response = supabase.rpc("restore_order_inventory", {"p_order_id": order_id}).execute()
    return response.data or []


async def cancel_pending_order(
    bot: Bot,
    order_id: str,
    *,
    telegram_user_id=None,
    customer_contact=None,
    restaurant_id=None,
    allow_unconfirmed_online=False,
    allow_confirmed_online=False,
) -> dict:
    query = supabase.table("orders").select(
        "id, restaurant_id, telegram_user_id, customer_contact, order_status, payment_method, payment_status, "
        "total_amount, order_type, kitchen_message_id, kitchen_message_text, "
        "restaurants(kitchen_chat_id)"
    ).eq("id", order_id)
    if telegram_user_id is not None:
        query = query.eq("telegram_user_id", telegram_user_id).eq("order_channel", "telegram")
    elif customer_contact is not None and restaurant_id is not None:
        query = query.eq("customer_contact", customer_contact).eq(
            "restaurant_id", restaurant_id
        ).eq("order_channel", "whatsapp")
    else:
        return {"result": "not_found", "order": None}

    response = query.execute()
    order = response.data[0] if response.data else None
    summary = {
        key: order.get(key)
        for key in ("id", "restaurant_id", "order_status", "payment_method", "total_amount", "order_type")
    } if order else None

    def result(code):
        return {"result": code, "order": summary}

    if not order:
        return result("not_found")
    permitted_unconfirmed_online = allow_unconfirmed_online and order.get("payment_status") != "confirmed"
    permitted_confirmed_online = allow_confirmed_online and order.get("payment_status") == "confirmed"
    if not (can_self_cancel(order) or permitted_unconfirmed_online or permitted_confirmed_online):
        if (
            order.get("payment_method") in {"Cash Payment", "Pay on Delivery"}
            and order.get("order_status") != "pending"
        ):
            return result("already_started")
        return result("not_allowed")

    updated = supabase.table("orders").update({
        "order_status": "cancelled",
    }).eq("id", order_id).eq("restaurant_id", order.get("restaurant_id")).eq(
        "order_status", "pending"
    ).select("id").execute()
    if not updated.data:
        return result("already_started")

    try:
        restored_items = await restore_inventory_for_order(order_id)
    except Exception:
        restored_items = []
        logging.exception("Failed to restore inventory for cancelled order %s", order_id)
    if restored_items:
        try:
            from whatsapp import sync_catalog_item_availability
            for item in restored_items:
                if (item.get("inventory_count") or 0) > 0:
                    try:
                        await sync_catalog_item_availability(
                            item.get("id"), True, supabase, restaurant_id=order.get("restaurant_id")
                        )
                    except Exception:
                        logging.exception(
                            "Failed to sync restored menu item availability for order %s", order_id
                        )
        except Exception:
            logging.exception("Failed to load catalog availability sync for order %s", order_id)

    restaurant_id = order.get("restaurant_id")
    kitchen_chat_id = (order.get("restaurants") or {}).get("kitchen_chat_id")
    kitchen_bot = delivery_bots.get(restaurant_id, bot)
    if kitchen_chat_id:
        try:
            message_id = order.get("kitchen_message_id")
            stored_text = order.get("kitchen_message_text")
            if not message_id or stored_text is None:
                raise ValueError("Kitchen message details are unavailable")
            await kitchen_bot.edit_message_text(
                chat_id=kitchen_chat_id,
                message_id=message_id,
                text=stored_text + "\n\n❌ <b>CANCELLED BY CUSTOMER</b>",
                reply_markup=None,
            )
        except Exception:
            logging.exception("Failed to edit kitchen ticket for cancelled order %s", order_id)
            try:
                await kitchen_bot.send_message(
                    kitchen_chat_id, f"❌ ORDER #{str(order_id)[:8]} CANCELLED by customer"
                )
            except Exception:
                logging.exception("Failed to notify kitchen of cancelled order %s", order_id)
    try:
        await refresh_kitchen_order_board(kitchen_bot, restaurant_id)
    except Exception:
        logging.exception("Failed to refresh kitchen board after cancelling order %s", order_id)

    summary["order_status"] = "cancelled"
    return result("cancelled")


def format_money(amount) -> str:
    return f"₦{float(amount):,.0f}"


def order_short_id(order_id: str) -> str:
    return order_id.replace("-", "")[:4].upper()


# Payment states where a manual bank transfer still needs kitchen review.
PENDING_PAYMENT_STATUSES = {"pending", "needs_review"}


def build_kitchen_keyboard(order: dict, payment: dict | None = None):
    """Build the kitchen ticket keyboard from the order's current database state.

    ``payment`` is the matching row from ``payments`` when the caller has it;
    otherwise ``orders.payment_status`` is authoritative. Callback ids are kept
    exactly as before so existing tickets keep working.
    """
    if not order:
        return None
    order_id = order.get("id")
    if not order_id:
        return None

    payment_method = order.get("payment_method")
    payment_status = (payment or {}).get("status") or order.get("payment_status")
    order_status = order.get("order_status") or "pending"
    order_type = order.get("order_type") or "dine_in"

    if payment_method == "Bank Transfer":
        if payment_status in PENDING_PAYMENT_STATUSES:
            return InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="✅ Confirm Payment", callback_data=f"confirm_pay_{order_id}"),
                InlineKeyboardButton(text="❌ Reject Payment", callback_data=f"reject_pay_{order_id}"),
            ]])
        if payment_status == "rejected":
            return None

    if payment_method == "Paystack" and payment_status != "confirmed":
        return None

    if order_status in {"pending", "received"}:
        return InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🍳 Mark as Preparing", callback_data=f"preparing_{order_id}"),
        ]])

    if order_status == "preparing":
        return InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="✅ Mark as Ready", callback_data=f"ready_{order_id}"),
        ]])

    if order_status == "ready":
        if order_type == "delivery" and not order.get("dispatch_sent_at"):
            return InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="🛵 Send to Rider", callback_data=f"dispatch_{order_id}"),
            ]])
        return None

    # delivered, cancelled and unknown states carry no kitchen controls.
    return None


def can_self_cancel(order: dict) -> bool:
    return (
        order.get("order_status") == "pending"
        and order.get("payment_method") in {"Cash Payment", "Pay on Delivery"}
    )


def available_payment_methods(order_type, pod_enabled, paystack_enabled, has_bank, transfer_enabled=False) -> list[str]:
    """Return enabled methods in the customer-facing order used by both channels."""
    methods = []
    if paystack_enabled and transfer_enabled:
        methods.append("transfer")
    if paystack_enabled:
        methods.append("paystack")
    if order_type == "dine_in":
        methods.append("cash")
    elif order_type == "pickup" and pod_enabled:
        methods.append("cash")
    if order_type == "delivery" and pod_enabled:
        methods.append("pod")
    if has_bank:
        methods.append("bank")
    return methods


def format_order_headline(order_type, table_number, payment_method, total, delivery_address=None):
    """Format the prominent location and payment lines for a kitchen ticket."""
    if order_type == "delivery":
        location_line = "🛵 DELIVERY"
    elif order_type == "pickup":
        location_line = "🏃 PICKUP"
    else:
        location_line = f"🪑 TABLE {tg_escape(str(table_number or 'Unknown'))} · DINE-IN"

    total_display = f"₦{Decimal(str(total or 0)):,.0f}"
    payment_lines = {
        "Cash Payment": f"💰 CASH · COLLECT {total_display}",
        "Pay on Delivery": f"💵 PAY ON DELIVERY · COLLECT {total_display}",
        "Bank Transfer": "🏦 BANK TRANSFER · VERIFY PROOF",
        "Paystack": "💳 PAID ONLINE (PAYSTACK)",
    }
    payment_line = payment_lines.get(payment_method, tg_escape(str(payment_method or "Unknown")).upper())
    return f"<b>{location_line}</b>", f"<b>{payment_line}</b>"


def format_kitchen_item_line(name, qty, picks):
    """Format one escaped kitchen ticket item with its selected modifiers."""
    modifier_labels = []
    for modifier_name, modifier_qty in picks or []:
        safe_modifier_name = tg_escape(str(modifier_name))
        modifier_qty = int(modifier_qty or 1)
        modifier_labels.append(
            f"{safe_modifier_name} x{modifier_qty}" if modifier_qty > 1
            else safe_modifier_name
        )
    modifiers = f" ({', '.join(modifier_labels)})" if modifier_labels else ""
    return f"• {tg_escape(str(name))}{modifiers} × {qty}"


def parse_created_at(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def summarize_order_items(order_items: list[dict], max_items: int = 3) -> str:
    parts = []
    for item in order_items or []:
        menu_item = item.get("menu_items") or {}
        name = menu_item.get("name", "Item")
        quantity = int(item.get("quantity") or 0)
        parts.append(f"{name} x{quantity}")

    if not parts:
        return "Items unavailable"

    visible = parts[:max_items]
    if len(parts) > max_items:
        visible.append(f"+{len(parts) - max_items} more")
    return ", ".join(visible)


def format_order_location(order: dict, include_type: bool = False) -> str:
    order_type = order.get("order_type") or "dine_in"
    if order_type == "delivery":
        address = order.get("delivery_address") or "No address"
        area = address.split(",")[0].strip()
        label = f"Delivery ({area[:28]})" if area else "Delivery"
    elif order_type == "pickup":
        label = "Pickup"
    else:
        table = order.get("restaurant_tables") or {}
        label = f"Table {table.get('table_number') or 'Unknown'}"

    if include_type and order_type == "dine_in":
        return f"{label} — Dine-in"
    return label


def filter_orders_visible_to_kitchen(orders: list[dict]) -> list[dict]:
    """Return orders that are allowed to appear in kitchen-facing views."""
    return [
        order for order in orders
        if not (
            order.get("payment_method") == "Paystack"
            and order.get("payment_status") != "confirmed"
        )
    ]


def build_kitchen_order_board_sections(orders: list[dict]):
    orders = filter_orders_visible_to_kitchen(orders)
    pending = [order for order in orders if order.get("order_status") == "pending"]
    preparing = [order for order in orders if order.get("order_status") == "preparing"]
    ready = sorted(
        [order for order in orders if order.get("order_status") == "ready"],
        key=lambda item: parse_created_at(item["created_at"]),
        reverse=True,
    )[:3]
    cancelled = sorted(
        [order for order in orders if order.get("order_status") == "cancelled"],
        key=lambda item: parse_created_at(item["created_at"]),
        reverse=True,
    )[:3]
    return pending, preparing, ready, cancelled


async def get_paystack_email_for_user(user_id: int) -> str:
    try:
        user = await bot.get_chat(user_id)
        if user.username:
            return f"{user.username}@mail.com"
    except Exception:
        pass
    return "guest@petbell.com.ng"


async def resolve_bank_code(bank_name: str) -> str | None:
    if not PAYSTACK_SECRET_KEY:
        return None

    client = http_clients.get_paystack_client()
    response = await client.get(
        f"{PAYSTACK_API_BASE}/bank",
        headers={"Authorization": f"Bearer {PAYSTACK_SECRET_KEY}"},
    )
    data = response.json()

    if not data.get("status") or not data.get("data"):
        return None

    normalized = bank_name.strip().lower()
    for bank in data["data"]:
        if bank.get("name", "").strip().lower() == normalized:
            return bank.get("code")
    return None


async def create_paystack_subaccount(restaurant_id: str) -> dict:
    if not PAYSTACK_SECRET_KEY:
        raise ValueError("Paystack is not configured")

    restaurant = supabase.table("restaurants")\
        .select("name, bank_name, account_number, account_name")\
        .eq("id", restaurant_id).execute()

    if not restaurant.data:
        raise ValueError("Restaurant not found")

    restaurant_data = restaurant.data[0]
    bank_code = await resolve_bank_code(restaurant_data.get("bank_name") or "")
    if not bank_code:
        raise ValueError("Could not resolve Paystack bank code for restaurant")

    # Commission is optional and may not exist yet; never put it in the hot select.
    commission = await get_restaurant_commission_percentage(restaurant_id)
    payload = {
        "business_name": restaurant_data["name"],
        "settlement_bank": bank_code,
        "account_number": restaurant_data["account_number"],
        "percentage_charge": float(commission)
    }

    client = http_clients.get_paystack_client()
    response = await client.post(
        f"{PAYSTACK_API_BASE}/subaccount",
        headers={
            "Authorization": f"Bearer {PAYSTACK_SECRET_KEY}",
            "Content-Type": "application/json"
        },
        json=payload
    )
    result = response.json()

    if not result.get("status") or not result.get("data"):
        raise ValueError(result.get("message") or "Failed to create Paystack subaccount")

    subaccount = result["data"]
    supabase.table("restaurants").update({
        "paystack_subaccount_code": subaccount["subaccount_code"],
        "paystack_enabled": True
    }).eq("id", restaurant_id).execute()

    return subaccount


async def create_paystack_payment_link(order_id: str, charge: PaystackCharge, email: str,
                                       subaccount_code: str, *, db=None,
                                       restaurant_id: str | None = None,
                                       channel: str = "telegram") -> str:
    if not PAYSTACK_SECRET_KEY:
        raise ValueError("Paystack is not configured")
    if not subaccount_code:
        raise ValueError("Paystack subaccount is not configured")

    callback_url = f"{os.getenv('FASTAPI_WEBHOOK_URL','https://api.petbell.com.ng')}/paystack/callback"
    payload = {
        "email": email,
        "amount": charge.charged_amount_kobo,
        "reference": order_id,
        "callback_url": callback_url,
        "subaccount": subaccount_code,
        "currency": "NGN",
        # Flat amount kept by the main account (fee + commission); the rest of
        # the charged amount goes to the restaurant subaccount.
        "transaction_charge": charge.transaction_charge_kobo,
        "bearer": "account",
    }

    # The stored payment row is the only authority for the amount we send.
    assert_paystack_amount(
        db if db is not None else supabase, order_id, charge,
        restaurant_id=restaurant_id, customer_channel=channel, flow="card",
    )
    client = http_clients.get_paystack_client()
    response = await client.post(
        f"{PAYSTACK_API_BASE}/transaction/initialize",
        headers={
            "Authorization": f"Bearer {PAYSTACK_SECRET_KEY}",
            "Content-Type": "application/json"
        },
        json=payload
    )
    result = response.json()

    if not result.get("status") or not result.get("data"):
        raise ValueError(result.get("message") or "Failed to initialize Paystack payment")

    return result["data"]["authorization_url"]


KITCHEN_ORDER_SELECT = (
    "id, restaurant_id, telegram_user_id, order_channel, order_type, order_status, "
    "payment_method, payment_status, dispatch_sent_at, customer_name, customer_contact, "
    "total_amount, delivery_fee, delivery_address, created_at, kitchen_message_id, "
    "kitchen_message_text, "
    "order_items(quantity, menu_items(name), order_item_modifiers(quantity, modifier_options(name))), "
    "restaurant_tables(table_number), restaurants(name, kitchen_chat_id, manager_telegram_id, "
    "dispatch_group_id, whatsapp_phone_number_id, whatsapp_access_token)"
)


def fetch_kitchen_order(order_id: str, restaurant_id: str | None = None) -> dict | None:
    """Fetch one kitchen ticket order, optionally scoped to its restaurant."""
    query = supabase.table("orders").select(KITCHEN_ORDER_SELECT).eq("id", order_id)
    if restaurant_id is not None:
        query = query.eq("restaurant_id", restaurant_id)
    response = query.limit(1).execute()
    return response.data[0] if response.data else None


def claim_order_status(order_id: str, restaurant_id: str, new_status: str, allowed_statuses) -> bool:
    """Atomically move an order forward; never allow a backwards transition."""
    response = supabase.table("orders").update({
        "order_status": new_status,
    }).eq("id", order_id).eq("restaurant_id", restaurant_id).in_(
        "order_status", list(allowed_statuses)
    ).select("id").execute()
    return bool(response.data)


def format_kitchen_ticket_text(order: dict, heading: str | None = None) -> str:
    """Render the kitchen ticket body from a database order row."""
    order_id = order.get("id")
    restaurant_name = (order.get("restaurants") or {}).get("name", "Restaurant")
    order_type = order.get("order_type", "dine_in")
    total_price = float(order.get("total_amount") or 0)
    payment_method = order.get("payment_method", "Unknown")
    customer_name = order.get("customer_name") or "Customer"

    table = order.get("restaurant_tables") or {}
    location_line, payment_line = format_order_headline(
        order_type, table.get("table_number"), payment_method, total_price,
        order.get("delivery_address"),
    )
    header = heading or "🆕 <b>NEW ORDER"
    order_text = f"{header} #{order_short_id(order_id)}</b>\n"
    order_text += f"🏪 {tg_escape(restaurant_name)}\n"
    order_text += "─────────────────\n"
    order_text += f"{location_line}\n{payment_line}\n"
    if order_type == "delivery":
        order_text += f"📍 {tg_escape(order.get('delivery_address') or 'No address provided')}\n"
    order_text += "─────────────────\n"

    for item in order.get("order_items") or []:
        menu_item = item.get("menu_items") or {}
        qty = int(item.get("quantity") or 0)
        name = menu_item.get("name", "Item")
        picks = []
        for modifier in item.get("order_item_modifiers") or []:
            option_name = (modifier.get("modifier_options") or {}).get("name")
            if option_name:
                picks.append((option_name, modifier.get("quantity") or 1))
        order_text += format_kitchen_item_line(name, qty, picks) + "\n"

    order_text += "─────────────────"
    order_text += f"\n💰 <b>{format_money(total_price)}</b>"
    delivery_fee = Decimal(str(order.get("delivery_fee") or 0))
    if delivery_fee > 0:
        order_text += f" (incl. ₦{delivery_fee:,.0f} delivery)"
    order_text += f"\n⏱ {datetime.now(pytz.timezone('Africa/Lagos')).strftime('%I:%M %p').lstrip('0')}"
    if payment_method == "Bank Transfer":
        order_text += "\n⏳ Status: Pending Verification"
    order_text += f"\n👤 Customer: {tg_escape(customer_name)}"
    if order.get("customer_contact"):
        order_text += f"\n📱 Contact: {tg_escape(str(order.get('customer_contact')))}"
    return order_text


async def send_fresh_kitchen_ticket(
    bot: Bot,
    order: dict,
    chat_id: int | str | None = None,
    payment: dict | None = None,
    heading: str | None = None,
):
    """Post a new kitchen ticket and remember it as the order's editable ticket."""
    if not order or not filter_orders_visible_to_kitchen([order]):
        return None
    kitchen_chat_id = chat_id or (order.get("restaurants") or {}).get("kitchen_chat_id")
    if not kitchen_chat_id:
        logging.warning("Cannot post kitchen ticket for order %s: no kitchen chat", order.get("id"))
        return None

    order_text = format_kitchen_ticket_text(order, heading=heading)
    keyboard = build_kitchen_keyboard(order, payment)
    try:
        sent_message = await call_with_retry_after(
            bot.send_message,
            kitchen_chat_id,
            text=order_text,
            reply_markup=keyboard,
        )
    except Exception:
        logging.exception("Failed to post kitchen ticket for order %s", order.get("id"))
        return None
    if sent_message is _RETRY_AFTER_FAILED:
        logging.warning("Kitchen ticket for order %s was rate limited twice", order.get("id"))
        return None

    try:
        supabase.table("orders").update({
            "kitchen_message_id": sent_message.message_id,
            "kitchen_message_text": order_text,
        }).eq("id", order.get("id")).eq(
            "restaurant_id", order.get("restaurant_id")
        ).execute()
    except Exception:
        logging.exception("Failed to save kitchen message details for order %s", order.get("id"))
    return sent_message


async def send_order_to_kitchen_from_db(bot: Bot, order_id: str):
    order = fetch_kitchen_order(order_id)
    if not order:
        return
    if not filter_orders_visible_to_kitchen([order]):
        logging.warning("Blocked unconfirmed Paystack kitchen notification for order %s", order_id)
        return
    if not (order.get("restaurants") or {}).get("kitchen_chat_id"):
        print("⚠️ No kitchen_chat_id configured for this restaurant")
        return

    await send_fresh_kitchen_ticket(bot, order)
    await refresh_kitchen_order_board(bot, order.get("restaurant_id"))


async def build_kitchen_order_board(restaurant_id: str) -> tuple[str, int]:
    lagos_tz = pytz.timezone("Africa/Lagos")
    now = datetime.now(lagos_tz)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=1)

    restaurant = supabase.table("restaurants")\
        .select("name")\
        .eq("id", restaurant_id)\
        .execute()
    restaurant_name = restaurant.data[0]["name"] if restaurant.data else "Restaurant"

    orders = supabase.table("orders")\
        .select("id, order_type, delivery_address, order_status, payment_status, payment_method, created_at, order_items(quantity, menu_items(name)), restaurant_tables(table_number)")\
        .eq("restaurant_id", restaurant_id)\
        .in_("order_status", ["pending", "preparing", "ready", "cancelled"])\
        .neq("payment_status", "rejected")\
        .gte("created_at", start.astimezone(pytz.utc).isoformat())\
        .lt("created_at", end.astimezone(pytz.utc).isoformat())\
        .order("created_at")\
        .execute()

    pending, preparing, ready, cancelled = build_kitchen_order_board_sections(orders.data or [])

    rush_label = "  🔥 RUSH HOUR" if len(pending) > RUSH_HOUR_PENDING_THRESHOLD else ""
    board = [
        f"📋 <b>LIVE ORDER BOARD — {tg_escape(restaurant_name)}</b>{rush_label}",
        f"Updated: {now.strftime('%I:%M %p').lstrip('0')}",
        "",
    ]

    def add_section(
        title: str,
        section_orders: list[dict],
        show_items: bool = True,
        max_orders: int = 20
    ):
        board.append(title)
        if not section_orders:
            board.append("No orders")
            board.append("")
            return

        visible_orders = section_orders[:max_orders]
        for order in visible_orders:
            short_id = order_short_id(order["id"])
            location = format_order_location(order)
            payment_note = ""
            if order.get("payment_status") == "pending":
                payment_note = " — payment check"

            if show_items:
                items = summarize_order_items(order.get("order_items") or [])
                board.append(
                    f"#{short_id} — {tg_escape(location)} — {tg_escape(items)}{payment_note}"
                )
            else:
                board.append(f"#{short_id} — {tg_escape(location)}")

        hidden_count = len(section_orders) - len(visible_orders)
        if hidden_count > 0:
            board.append(f"+{hidden_count} more")
        board.append("")

    add_section("🔴 <b>PENDING</b>", pending)
    add_section("🟡 <b>PREPARING</b>", preparing)
    add_section("✅ <b>READY (last 3)</b>", ready, show_items=False)
    add_section("❌ <b>CANCELLED (last 3)</b>", cancelled, show_items=False)

    board.append("Use the buttons on each order message to update status.")
    return "\n".join(board), len(pending)


async def send_rush_hour_alert_if_needed(bot: Bot, restaurant: dict, pending_count: int, today: str):
    if pending_count <= RUSH_HOUR_PENDING_THRESHOLD:
        return

    if restaurant.get("kitchen_rush_alert_date") == today:
        return

    manager_id = restaurant.get("manager_telegram_id")
    if not manager_id:
        return

    try:
        sent = await call_with_retry_after(
            bot.send_message,
            int(manager_id),
            f"⚠️ <b>{pending_count} orders pending at {tg_escape(restaurant.get('name', 'Restaurant'))}.</b>\n"
            "Kitchen may need support.",
        )
        if sent is _RETRY_AFTER_FAILED:
            return
        supabase.table("restaurants")\
            .update({"kitchen_rush_alert_date": today})\
            .eq("id", restaurant["id"])\
            .execute()
    except Exception as e:
        print(f"Failed to send rush hour alert: {e}")


async def refresh_kitchen_order_board(bot: Bot, restaurant_id: str):
    restaurant_response = supabase.table("restaurants")\
        .select("id, name, kitchen_chat_id, manager_telegram_id, kitchen_board_message_id, kitchen_board_message_date, kitchen_board_pinned, kitchen_rush_alert_date")\
        .eq("id", restaurant_id)\
        .execute()

    if not restaurant_response.data:
        return

    restaurant = restaurant_response.data[0]
    kitchen_chat_id = restaurant.get("kitchen_chat_id")
    if not kitchen_chat_id:
        return

    lagos_tz = pytz.timezone("Africa/Lagos")
    today = datetime.now(lagos_tz).date().isoformat()
    board_text, pending_count = await build_kitchen_order_board(restaurant_id)

    message_id = restaurant.get("kitchen_board_message_id")
    message_date = restaurant.get("kitchen_board_message_date")
    board_pinned = restaurant.get("kitchen_board_pinned") is True

    if message_id and message_date == today and board_pinned:
        try:
            edited = await call_with_retry_after(
                bot.edit_message_text,
                text=board_text,
                chat_id=kitchen_chat_id,
                message_id=int(message_id),
            )
            if edited is _RETRY_AFTER_FAILED:
                logging.error("Kitchen order board edit was rate limited twice; creating a new board")
            else:
                await send_rush_hour_alert_if_needed(bot, restaurant, pending_count, today)
                return
        except Exception as e:
            logging.error(f"Failed to edit kitchen order board, creating a new one: {e}")

    try:
        sent_message = await call_with_retry_after(bot.send_message, kitchen_chat_id, board_text)
        if sent_message is _RETRY_AFTER_FAILED:
            raise RuntimeError("kitchen board send was rate limited twice")
        board_pinned = False
        try:
            await bot.pin_chat_message(
                chat_id=kitchen_chat_id,
                message_id=sent_message.message_id,
                disable_notification=True
            )
            board_pinned = True
        except Exception as e:
            print(
                f"Failed to pin kitchen order board: {e}. "
                "If this says not enough rights, promote the bot to admin with Pin Messages permission."
            )

        supabase.table("restaurants")\
            .update({
                "kitchen_board_message_id": sent_message.message_id,
                "kitchen_board_message_date": today,
                "kitchen_board_pinned": board_pinned,
            })\
            .eq("id", restaurant_id)\
            .execute()

        restaurant["kitchen_board_message_id"] = sent_message.message_id
        restaurant["kitchen_board_message_date"] = today
        restaurant["kitchen_board_pinned"] = board_pinned
        await send_rush_hour_alert_if_needed(bot, restaurant, pending_count, today)
    except Exception as e:
        print(f"Failed to refresh kitchen order board: {e}")


async def get_categories(restaurant_id: str, menu_filter: str | None = None):
    """Get active categories for restaurant"""
    query = supabase.table("menu_categories")\
        .select("*")\
        .eq("restaurant_id", restaurant_id)\
        .eq("is_active", True)

    if menu_filter:
        query = query.ilike("name", f"{menu_filter} —%")

    response = query.order("display_order").execute()
    return response.data


async def get_menu_items(category_id: str):
    """Get available items in category"""
    response = supabase.table("menu_items")\
        .select("*")\
        .eq("category_id", category_id)\
        .eq("is_available", True)\
        .order("name")\
        .execute()
    return response.data


async def get_cart_summary(user_id: int, restaurant_id: str):
    """Get cart items from FSM state - returns dict {menu_item_id: {name, price, qty}}"""
    # This is stored in FSM state, not DB
    # We'll manage cart in memory via state since it's temporary
    return {}

async def send_receipt_to_customer(bot: Bot, user_id: int, order_id: str, *, release: bool = False, restaurant_id: str | None = None):
    """Generate and send PDF receipt to customer"""
    if await is_staff(supabase, user_id=user_id):
        logging.info(
            "Skipping receipt for staff telegram_user_id=%s order_id=%s",
            user_id, order_id,
        )
        return False
    try:
        # Get order details
        if not restaurant_id:
            return False
        order = supabase.table("orders")\
            .select("*, order_items(*, menu_items(name, price)), restaurant_tables(table_number), restaurants(name, phone)")\
            .eq("id", order_id)\
            .eq("restaurant_id", restaurant_id)\
            .execute()
        
        if not order.data:
            return False
        
        order_data = order.data[0]
        if receipt_is_held(order_data.get("payment_method"), release):
            logging.info("Receipt held until order is ready for order %s", order_id)
            return False
        
        # Prepare receipt data
        items = []
        for item in order_data.get("order_items") or []:
            menu_item = item.get("menu_items") or {}
            items.append({
                'name': menu_item.get("name", "Item"),
                'qty': item["quantity"],
                'price': float(item["unit_price"]),
                'total': float(item["subtotal"])
            })
        
        restaurant_table = order_data.get("restaurant_tables") or {}
        restaurant = order_data.get("restaurants") or {}

        delivery_fee = float(order_data.get("delivery_fee") or 0)
        order_total = float(order_data.get("total_amount") or 0)
        item_subtotal = order_total - delivery_fee if order_total >= delivery_fee else order_total

        receipt_data = {
            'order_id': order_id,
            'restaurant_name': restaurant.get("name", "Restaurant"),
            'restaurant_phone': restaurant.get("phone", ""),
            'table_number': restaurant_table.get("table_number") or format_order_location(order_data, include_type=True),
            'customer_name': order_data.get("customer_name") or "Customer",
            'created_at': datetime.fromisoformat(order_data["created_at"].replace('Z', '+00:00')),
            'items': items,
            'subtotal': item_subtotal,
            'tax': 0,
            'delivery_fee': delivery_fee,
            'total': order_total,
            'payment_method': order_data.get("payment_method") or "Unknown",
            'payment_status': order_data.get("payment_status") or "unknown"
        }
        
        # Generate PDF
        pdf_path = await generate_receipt_pdf(receipt_data)
        
        # Send to customer
        receipt_file = FSInputFile(pdf_path)
        await bot.send_document(
            user_id,
            receipt_file,
            caption=f"📄 Receipt for Order #{order_id[:8]}\n\nThank you for your order!"
        )
        
        # Clean up
        os.remove(pdf_path)
        
        logging.info(f"Receipt sent to user {user_id} for order {order_id}")
        return True
        
    except Exception as e:
        logging.error(f"Failed to send receipt: {e}")
        return False


async def send_order_receipt(bot: Bot, order: dict, order_id: str, *, release: bool = False) -> bool:
    """Send a receipt through the customer channel recorded on an order."""
    if order.get("order_channel") == "whatsapp":
        from whatsapp import send_whatsapp_receipt
        return await send_whatsapp_receipt(supabase, order, order_id, release=release)

    user_id = order.get("telegram_user_id")
    if not user_id:
        return False
    if await is_staff(supabase, user_id=user_id):
        logging.info(
            "Skipping receipt for staff telegram_user_id=%s order_id=%s",
            user_id, order_id,
        )
        return False
    return await send_receipt_to_customer(bot, user_id, order_id, release=release, restaurant_id=order.get("restaurant_id"))


async def try_send_receipt_after_order(bot: Bot, message: types.Message, user_id: int, order_id: str):
    try:
        receipt_sent = await send_receipt_to_customer(bot, user_id, order_id)
    except Exception as e:
        print(f"Receipt generation failed for order {order_id}: {e}")
        receipt_sent = False

    # Deliberately held receipts and delivery failures are left for staff handling.


async def load_pending_reorder(message: types.Message, state: FSMContext):
    data = await state.get_data()
    pending_cart = data.get("pending_reorder_cart")
    pending_restaurant = data.get("pending_reorder_restaurant_id")
    active_restaurant = data.get("restaurant_id")
    table_number = data.get("table_number")  # None means external

    if not pending_cart or pending_restaurant != active_restaurant:
        return False

    # Load the cart first
    await state.update_data(
        cart=pending_cart,
        pending_reorder_cart=None,
        pending_reorder_restaurant_id=None
    )

    cart_text = "🔄 Your saved reorder has been loaded!\n\n"
    total = 0
    for item in pending_cart.values():
        item_total = item["price"] * item["qty"]
        cart_text += f"• {item['qty']}x {tg_escape(item['name'])} — ₦{item_total:,.0f}\n"
        total += item_total
    cart_text += f"\n💰 Total: ₦{total:,.0f}"

    await message.answer(cart_text)

    # If external table, still ask delivery or pickup before proceeding
    if table_number is None or table_number == "EXTERNAL":
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🚗 Delivery", callback_data="order_type_delivery")],
            [InlineKeyboardButton(text="🏃 Pickup", callback_data="order_type_pickup")]
        ])
        await message.answer(
            "How would you like to receive your order?",
            reply_markup=keyboard
        )
        return True  # stop here, let them pick delivery/pickup first

    # Dine-in — go straight to cart confirmation
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Confirm Order", callback_data="confirm_order")],
        [InlineKeyboardButton(text="🛒 View Cart", callback_data="view_cart")],
        [InlineKeyboardButton(text="🏠 Main Menu", callback_data="main_menu")]
    ])
    await message.answer(
        "What would you like to do?",
        reply_markup=keyboard
    )
    return True


# ========== CHECK SUBSCRIPTIONS AND UPDATE SUBCRIPTIONS ===============
async def is_subscription_active(restaurant_id: str) -> bool:
    result = supabase.table("restaurants")\
        .select("subscription_status, subscription_expires_at")\
        .eq("id", restaurant_id)\
        .execute()
    if not result.data:
        return False
    
    restaurant = result.data[0]
    status = restaurant.get("subscription_status")
    expires_at = restaurant.get("subscription_expires_at")
    
    if status not in ("trialing", "active"):
        return False
    
    # No expiry date = permanent/manual subscription — treat as active
    if not expires_at:
        return True
    
    # Has expiry date — check it hasn't passed
    expiry = datetime.fromisoformat(expires_at.replace('Z', '+00:00'))
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=pytz.utc)
        
    return expiry > datetime.now(pytz.utc)

async def upgrade_restaurant(restaurant_id: str, plan: str = "pro", days: int = 30):
    supabase.table("restaurants")\
        .update({
            "plan": plan,
            "subscription_status": "active",
            "subscription_expires_at": (datetime.now(pytz.utc) + timedelta(days=days)).isoformat()
        })\
        .eq("id", restaurant_id)\
        .execute()


# ========== COMMAND HANDLERS ==========
@dp.message(CommandStart())
async def start(message: types.Message, state: FSMContext, bot: Bot, delivery_restaurant_id: str | None = None):
    if delivery_restaurant_id:
        await start_delivery_session(message, state, bot, delivery_restaurant_id)
        return

    args = message.text.split()
    user_id = message.from_user.id
    
    print("="*50)
    print(f"RAW MESSAGE: '{message.text}'")
    print(f"ARGS: {args}")
    print("="*50)
    
    if len(args) < 2:
        await message.answer(
            "Please scan a QR code from the restaurant to begin ordering.\n\n"
            "🪑 Table QR = Dine-in\n"
            "🏠 Restaurant QR = Delivery/Pickup"
        )
        return
    
    public_code = args[1]
    print(f"PUBLIC CODE: '{public_code}'")
    
    try:
        # Look up in restaurant_tables (includes both regular tables and external)
        table = supabase.table("restaurant_tables")\
            .select("id, table_number, restaurant_id, menu_filter, restaurants(id, name, kitchen_chat_id)")\
            .eq("public_code", public_code)\
            .eq("is_active", True)\
            .execute()
        
        print(f"Query result: {table.data}")
        
        if not table.data:
            await message.answer("Invalid QR code. Please contact staff.")
            return
        
        table_data = table.data[0]
        restaurant_data = table_data["restaurants"]
        
        table_id = table_data["id"]
        table_number = table_data["table_number"]
        menu_filter = table_data.get("menu_filter")
        restaurant_id = table_data["restaurant_id"]
        restaurant_name = restaurant_data["name"]
        kitchen_chat_id = restaurant_data["kitchen_chat_id"]

        print( "SUB CHECK - restaurant_id:", restaurant_id)
        # Check if restaurant subscription is active
        if not await is_subscription_active(restaurant_id):
            await message.answer(
                "⚠️ This restaurant's subscription is currently inactive.\n"
                "Please contact the restaurant staff."
            )
            return

            # Check if first-time user
        user_history = supabase.table("orders")\
            .select("id")\
            .eq("telegram_user_id", user_id)\
            .limit(1)\
            .execute()
        
        if not user_history.data:
            # Send welcome message with tips
            await message.answer(
                "👋 Welcome! Here's how to order:\n\n"
                "1️⃣ Browse menu categories\n"
                "2️⃣ Add items to cart 🛒\n"
                "3️⃣ Confirm & pay\n"
                "4️⃣ Wait for notification when ready!\n\n"
                "💡 Tip: You can /cancel anytime\n\n"
                "Ordering powered by Chowlin 🍽️"
            )
        
        # Check if this is external order (table_number is NULL or 'EXTERNAL')
        if table_number is None or table_number == 'EXTERNAL':
            # EXTERNAL ORDER (delivery/pickup)
            print(f"✅ EXTERNAL ORDER: {restaurant_name}")
            await handle_external_order(message, state, restaurant_id, restaurant_name, kitchen_chat_id, table_id, menu_filter)
        else:
            # DINE-IN ORDER (has table number)
            print(f"✅ DINE-IN: Table {table_number} at {restaurant_name}")
            await handle_dine_in_order(message, state, restaurant_id, restaurant_name, kitchen_chat_id, table_id, table_number, menu_filter)
        
    except Exception as e:
        print(f"Error: {e}")
        import traceback
        traceback.print_exc()
        await message.answer("Invalid QR code. Please try again.")


    

async def handle_dine_in_order(message: types.Message, state: FSMContext, restaurant_id: str, restaurant_name: str, kitchen_chat_id: int, table_id: str, table_number: str, menu_filter: str | None = None):
    """Handle dine-in order"""
    
    # Initialize cart for DINE-IN
    await state.update_data(
        restaurant_id=restaurant_id,
        table_id=table_id,
        restaurant_name=restaurant_name,
        table_number=table_number,
        menu_filter=menu_filter,
        kitchen_chat_id=kitchen_chat_id,
        order_type="dine_in",
        cart={}
    )
    
    if await load_pending_reorder(message, state):
        return  # reorder loaded, skip normal menu display


    # Get categories
    categories = await get_categories(restaurant_id, menu_filter)
    
    if not categories:
        await message.answer("No menu available. Please contact staff.")
        return
    
    # Build keyboard
    keyboard = InlineKeyboardBuilder()
    for category in categories:
        keyboard.add(InlineKeyboardButton(
            text=category["name"], 
            callback_data=f"cat_{category['id']}"
        ))
    keyboard.adjust(3)
    keyboard.row(InlineKeyboardButton(text="🛒 View Cart", callback_data="view_cart"))
    
    await message.answer(
        f"Welcome to <b>{tg_escape(restaurant_name)}</b>!\n"
        f"🪑 Dine-in - Table <b>{tg_escape(table_number)}</b>\n\n"
        f"Choose a category:",
        reply_markup=keyboard.as_markup()
    )


async def handle_external_order(message: types.Message, state: FSMContext, restaurant_id: str, restaurant_name: str, kitchen_chat_id: int, table_id: str, menu_filter: str | None = None):
    """Handle external order (delivery/pickup)"""
    
    # Store restaurant info in state
    await state.update_data(
        restaurant_id=restaurant_id,
        restaurant_name=restaurant_name,
        kitchen_chat_id=kitchen_chat_id,
        table_id=table_id,  # Still store the "EXTERNAL" table_id
        table_number=None,
        menu_filter=menu_filter,
        cart={}
    )

    if await load_pending_reorder(message, state):
        return
    
    # Ask order type
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🚗 Delivery", callback_data="order_type_delivery")],
        [InlineKeyboardButton(text="🏃 Pickup", callback_data="order_type_pickup")]
    ])
    
    await message.answer(
        f"Welcome to <b>{tg_escape(restaurant_name)}</b>!\n\n"
        f"How would you like to receive your order?",
        reply_markup=keyboard
    )




@dp.callback_query(F.data == "order_type_delivery")
async def order_type_delivery(callback_query: types.CallbackQuery, state: FSMContext):
    await state.update_data(order_type="delivery")
    
    await callback_query.message.answer(
        "📍 <b>Enter your delivery address</b>\n\n"
        "You can either:\n\n"
        "📌 <b>Share your location</b> — tap the 📎 paperclip icon "
        "at the bottom of your screen → tap <b>Location</b> → "
        "tap <b>Send My Current Location</b>\n\n"
        "✍️ <b>Or type your address</b> — e.g:\n"
        "<i>12 Adeola Street, Minna, Niger State</i>"
    )
    await state.set_state(OrderStates.waiting_for_address)
    await callback_query.answer()

@dp.callback_query(F.data == "order_type_pickup")
async def order_type_pickup(callback_query: types.CallbackQuery, state: FSMContext):
    """Handle pickup order selection"""
    
    await state.update_data(order_type="pickup")
    
    await callback_query.message.answer(
        "✅ You selected Pickup!\n\n"
        "You'll collect your order from the restaurant."
    )
    
    await show_menu_categories(callback_query.message, state)
    await callback_query.answer()




@dp.message(OrderStates.waiting_for_address, F.location)
async def receive_location(message: types.Message, state: FSMContext):
    lat = message.location.latitude
    lon = message.location.longitude

    # Save coordinates immediately so we don't lose them if reverse geocoding fails.
    fallback_address = format_delivery_coordinates(lat, lon)
    await state.update_data(
        delivery_address=fallback_address,
        delivery_lat=lat,
        delivery_lon=lon
    )

    resolved = await reverse_geocode(lat, lon)
    address = resolved or fallback_address

    # Update the address if we resolved a more user-friendly label.
    await state.update_data(delivery_address=address)
    
    await message.answer(
        f"✅ Location received!\n\n"
        f"📍 <b>{tg_escape(address)}</b>\n\n"
        f"Is this correct?",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ Yes, correct", callback_data="address_confirmed")],
            [InlineKeyboardButton(text="✍️ No, type it instead", callback_data="address_retype")]
        ])
    )


@dp.message(OrderStates.waiting_for_address, F.text)
async def receive_address(message: types.Message, state: FSMContext):
    address = message.text.strip()
    if len(address) < 10:
        await message.answer("⚠️ Please enter a complete address or share your location.")
        return
    await state.update_data(
        delivery_address=address,
        delivery_lat=None,
        delivery_lon=None
    )
    await message.answer(f"✅ Delivery address saved:\n<b>{tg_escape(address)}</b>\n\nNow let's see the menu!")
    await state.set_state(None)
    await proceed_after_address(message, state)


@dp.callback_query(F.data == "address_confirmed")
async def address_confirmed(callback_query: types.CallbackQuery, state: FSMContext):
    await state.set_state(None)
    await proceed_after_address(callback_query.message, state)
    await callback_query.answer()


@dp.callback_query(F.data == "address_retype")
async def address_retype(callback_query: types.CallbackQuery, state: FSMContext):
    await callback_query.message.answer("✍️ Please type your delivery address:")
    await callback_query.answer()

async def show_menu_categories(message: types.Message, state: FSMContext):
    """Show menu categories"""
    
    data = await state.get_data()
    restaurant_id = data.get("restaurant_id")
    restaurant_name = data.get("restaurant_name", "Restaurant")
    menu_filter = data.get("menu_filter")
    
    categories = await get_categories(restaurant_id, menu_filter)
    
    if not categories:
        await message.answer("No menu available. Please contact staff.")
        return
    
    keyboard = InlineKeyboardBuilder()
    for category in categories:
        keyboard.add(InlineKeyboardButton(
            text=category["name"], 
            callback_data=f"cat_{category['id']}"
        ))
    keyboard.adjust(3)
    keyboard.row(InlineKeyboardButton(text="🛒 View Cart", callback_data="view_cart"))
    
    await message.answer(
        f"{tg_escape(restaurant_name)}\nChoose a category:",
        reply_markup=keyboard.as_markup()
    )   
    # ========== MENU NAVIGATION ==========

@dp.callback_query(F.data == "main_menu")
async def go_to_main_menu(callback_query: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    restaurant_id = data.get("restaurant_id")
    restaurant_name = data.get("restaurant_name", "Restaurant")
    menu_filter = data.get("menu_filter")
    
    if not restaurant_id:
        await callback_query.message.answer("Session expired. Please /start again.")
        await callback_query.answer()
        return
    
    categories = await get_categories(restaurant_id, menu_filter)
    
    keyboard = InlineKeyboardBuilder()
    for category in categories:
        keyboard.add(InlineKeyboardButton(
            text=category["name"],
            callback_data=f"cat_{category['id']}"
        ))
    keyboard.adjust(3)
    keyboard.row(InlineKeyboardButton(text="🛒 View Cart", callback_data="view_cart"))
    
    await callback_query.message.answer(
        f"{tg_escape(restaurant_name)}\nChoose a category:",
        reply_markup=keyboard.as_markup()
    )
    await callback_query.answer()


@dp.callback_query(F.data.startswith("cat_"))
async def show_menu(callback_query: types.CallbackQuery, state: FSMContext):
    category_id = callback_query.data.replace("cat_", "")
    data = await state.get_data()
    restaurant_id = data.get("restaurant_id")
    menu_filter = data.get("menu_filter")
    
    # Get category details
    category_query = supabase.table("menu_categories")\
        .select("name, restaurant_id")\
        .eq("id", category_id)

    if restaurant_id:
        category_query = category_query.eq("restaurant_id", restaurant_id)

    category = category_query.execute()
    
    if not category.data:
        await callback_query.answer("Category not found!")
        return

    category_name = category.data[0]["name"]
    if menu_filter and not category_name.lower().startswith(f"{menu_filter.lower()} —"):
        await callback_query.answer("Category not available for this table.")
        return
    
    # Get menu items
    items = await get_menu_items(category_id)
    
    if not items:
        await callback_query.message.answer("No items available in this category.")
        await callback_query.answer()
        return
    
    keyboard = InlineKeyboardBuilder()
    for item in items:
        keyboard.add(InlineKeyboardButton(
            text=f"{item['name']} - ₦{float(item['price']):,.0f}",
            callback_data=f"item_{item['id']}"
        ))
    keyboard.adjust(2)
    keyboard.row(
        InlineKeyboardButton(text="🛒 View Cart", callback_data="view_cart"),
        InlineKeyboardButton(text="🏠 Main Menu", callback_data="main_menu")
    )
    
    await callback_query.message.answer(
        f"{tg_escape(category_name)}:\n\nSelect an item:",
        reply_markup=keyboard.as_markup()
    )
    await callback_query.answer()


# ========== ITEM SELECTION ==========

@dp.callback_query(F.data.startswith("item_"))
async def select_quantity(callback_query: types.CallbackQuery, state: FSMContext):
    menu_item_id = callback_query.data.replace("item_", "")
    
    # Get item details
    item = supabase.table("menu_items")\
        .select("name, price, item_type")\
        .eq("id", menu_item_id)\
        .execute()
    
    if not item.data:
        await callback_query.answer("Item not found!")
        return
    
    if item.data[0]["item_type"] == "composite":
            await start_composite_item(callback_query, state, menu_item_id)
            return
    
    # Store current item in state
    await state.update_data(current_item_id=menu_item_id)
    
    keyboard = InlineKeyboardBuilder()
    for i in range(1, 6):
        keyboard.add(InlineKeyboardButton(
            text=str(i),
            callback_data=f"qty_{menu_item_id}_{i}"
        ))
    keyboard.add(InlineKeyboardButton(
        text="Custom",
        callback_data=f"custom_{menu_item_id}"
    ))
    keyboard.adjust(3)
    keyboard.row(
        InlineKeyboardButton(text="🛒 View Cart", callback_data="view_cart"),
        InlineKeyboardButton(text="🏠 Main Menu", callback_data="main_menu")
    )
    
    await callback_query.message.answer(
        f"Select quantity for {tg_escape(item.data[0]['name'])}:",
        reply_markup=keyboard.as_markup()
    )
    await callback_query.answer()


@dp.callback_query(F.data.startswith("qty_"))
async def add_to_cart(callback_query: types.CallbackQuery, state: FSMContext):
    parts = callback_query.data.split("_")
    menu_item_id = parts[1]
    quantity = int(parts[2])
    
    # Get item details from DB
    item = supabase.table("menu_items")\
        .select("name, price")\
        .eq("id", menu_item_id)\
        .execute()
    
    if not item.data:
        await callback_query.answer("Item not found!")
        return
    
    item_data = item.data[0]
    
    # Update cart in state
    data = await state.get_data()
    cart = data.get("cart", {})
    
    if menu_item_id in cart:
        cart[menu_item_id]["qty"] += quantity
    else:
        cart[menu_item_id] = {
            "name": item_data["name"],
            "price": float(item_data["price"]),
            "qty": quantity,
            "menu_item_id": menu_item_id,   
        }
    
    await state.update_data(cart=cart)
    
    await callback_query.message.answer(
        f"✅ Added {quantity}x {tg_escape(item_data['name'])} to cart!"
    )
    
    # Show main menu
    await go_to_main_menu(callback_query, state)
    await callback_query.answer()


@dp.callback_query(F.data.startswith("custom_"))
async def ask_custom_quantity(callback_query: types.CallbackQuery, state: FSMContext):
    menu_item_id = callback_query.data.replace("custom_", "")
    
    # Get item name
    item = supabase.table("menu_items")\
        .select("name")\
        .eq("id", menu_item_id)\
        .execute()
    
    await state.update_data(ordering_item_id=menu_item_id)
    await state.set_state(OrderStates.waiting_for_quantity)
    
    await callback_query.message.answer(
        f"How many {tg_escape(item.data[0]['name'])} would you like? 🔢\n"
        "Please enter a number:"
    )
    await callback_query.answer()


@dp.message(OrderStates.waiting_for_quantity)
async def handle_custom_quantity(message: types.Message, state: FSMContext):
    if not message.text.isdigit():
        await message.answer("⚠️ Please enter a valid number.")
        return
    
    quantity = int(message.text)
    
    if quantity <= 0:
        await message.answer("⚠️ Quantity must be greater than zero.")
        return
    
    data = await state.get_data()
    menu_item_id = data.get("ordering_item_id")
    
    # Get item details
    item = supabase.table("menu_items")\
        .select("name, price")\
        .eq("id", menu_item_id)\
        .execute()
    
    if not item.data:
        await message.answer("Item not found!")
        return
    
    item_data = item.data[0]
    
    # Update cart
    cart = data.get("cart", {})
    
    if menu_item_id in cart:
        cart[menu_item_id]["qty"] += quantity
    else:
        cart[menu_item_id] = {
            "name": item_data["name"],
            "price": float(item_data["price"]),
            "qty": quantity,
            "menu_item_id": menu_item_id,
        }
    
    await state.update_data(cart=cart)
    
    await message.answer(f"✅ Added {quantity}x {tg_escape(item_data['name'])} to cart!")
    
    # Clear waiting state
    await state.set_state(None)
    
    # Show categories
    restaurant_id = data.get("restaurant_id")
    menu_filter = data.get("menu_filter")
    categories = await get_categories(restaurant_id, menu_filter)
    
    keyboard = InlineKeyboardBuilder()
    for category in categories:
        keyboard.add(InlineKeyboardButton(
            text=category["name"],
            callback_data=f"cat_{category['id']}"
        ))
    keyboard.adjust(3)
    keyboard.row(InlineKeyboardButton(text="🛒 View Cart", callback_data="view_cart"))
    
    await message.answer(
        "Choose a category:",
        reply_markup=keyboard.as_markup()
    )


# ========== CART MANAGEMENT ==========

@dp.message(Command("set_delivery_fee"))
async def set_delivery_fee(message: types.Message):
    """Admin: /set_delivery_fee <restaurant_id> flat <amount> or /set_delivery_fee <restaurant_id> none"""
    if message.from_user.id != int(ADMIN_TELEGRAM_ID):
        return

    args = message.text.split()
    if len(args) < 3:
        await message.answer(
            "Usage: /set_delivery_fee <restaurant_id> flat <amount>\n"
            "       /set_delivery_fee <restaurant_id> none"
        )
        return

    restaurant_id, fee_type = args[1], args[2]
    if fee_type == "flat" and len(args) >= 4:
        supabase.table("restaurants").update({
            "delivery_fee_type": "flat",
            "delivery_fee_flat": float(args[3])
        }).eq("id", restaurant_id).execute()
        await message.answer(f"✅ Flat delivery fee set to ₦{float(args[3]):,.0f}")
    elif fee_type == "none":
        supabase.table("restaurants").update({
            "delivery_fee_type": "none",
            "delivery_fee_flat": 0
        }).eq("id", restaurant_id).execute()
        await message.answer("✅ Delivery fee removed.")
    elif fee_type == "zone":
        supabase.table("restaurants").update({
            "delivery_fee_type": "zone"
        }).eq("id", restaurant_id).execute()
        await message.answer("✅ Zone-based delivery enabled. Use /add_zone to add zones.")
    else:
        await message.answer("Unsupported fee type. Use flat, none, or zone.")


@dp.message(Command("add_zone"))
async def add_delivery_zone(message: types.Message):
    """Admin: /add_zone <restaurant_id> <fee> <zone name>"""
    if message.from_user.id != int(ADMIN_TELEGRAM_ID):
        return

    args = message.text.split(maxsplit=3)
    if len(args) < 4:
        await message.answer("Usage: /add_zone <restaurant_id> <fee> <zone name>")
        return

    restaurant_id, fee, zone_name = args[1], float(args[2]), args[3]
    supabase.table("delivery_zones").insert({
        "restaurant_id": restaurant_id,
        "zone_name": zone_name,
        "fee": fee,
        "is_active": True
    }).execute()
    await message.answer(f"✅ Zone '{tg_escape(zone_name)}' added — ₦{fee:,.0f}")


@dp.callback_query(F.data == "view_cart")
async def view_cart(callback_query: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    cart = data.get("cart", {})
    
    if not cart:
        await callback_query.message.answer("Your cart is empty. 🛒")
        await callback_query.answer()
        return
    
    # Build cart display
    cart_text = "🛒 Your Cart:\n\n"
    total_price = 0
    total_items = 0
    
    for menu_item_id, item in cart.items():
        qty = item["qty"]
        price = item["price"]
        item_total = price * qty
        
        cart_text += f"• {qty}x {tg_escape(item['name'])} - ₦{price:,.0f} = ₦{item_total:,.0f}\n"
        total_price += item_total
        total_items += qty
    
    cart_text += f"\n📊 Total Items: {total_items}"
    cart_text += f"\n💰 Total Price: ₦{total_price:,.0f}"
    
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Confirm Order", callback_data="confirm_order")],
        [InlineKeyboardButton(text="🗑 Clear Cart", callback_data="clear_cart")],
        [InlineKeyboardButton(text="🏠 Main Menu", callback_data="main_menu")]
    ])
    
    await callback_query.message.answer(cart_text, reply_markup=keyboard)
    await callback_query.answer()


@dp.callback_query(F.data == "clear_cart")
async def handle_clear_cart(callback_query: types.CallbackQuery, state: FSMContext):
    await state.update_data(cart={})
    await callback_query.message.answer("🗑 Your cart has been cleared.")
    await callback_query.answer()


# ========== ORDER CONFIRMATION ==========

@dp.callback_query(F.data == "confirm_order")
async def confirm_order(callback_query: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    cart = data.get("cart", {})
    
    if not cart:
        await callback_query.message.answer(
            "🛒 Your cart is empty.\n\n"
            "⚠️ If you had items in your cart, your session may have "
            "expired. Please scan the QR code again to restart."
        )
        await callback_query.answer()
        return

    subtotal = sum(item["price"] * item["qty"] for item in cart.values())
    order_type = data.get("order_type", "dine_in")
    restaurant_settings = {}
    if data.get("restaurant_id"):
        restaurant_state = supabase.table("restaurants")\
            .select("delivery_fee_type, pay_on_delivery_enabled, bank_name, account_number, paystack_enabled, paystack_subaccount_code")\
            .eq("id", data["restaurant_id"])\
            .execute()
        restaurant_settings = restaurant_state.data[0] if restaurant_state.data else {}

    delivery_fee = 0
    zone_name = None
    if order_type == "delivery":
        fee_type = restaurant_settings.get("delivery_fee_type", "none")
        if fee_type == "zone" and data.get("delivery_zone_fee") is None:
            await callback_query.message.answer(
                "📍 Please select your delivery zone before continuing."
            )
            await callback_query.answer()
            return
        delivery_fee, zone_name = await get_delivery_fee(data.get("restaurant_id"), state)

    total = subtotal + delivery_fee
    await state.update_data(total_price=total, delivery_fee=delivery_fee)

    summary = f"🛒 Order Summary\n\n"
    summary += f"Subtotal: ₦{subtotal:,.0f}\n"
    if delivery_fee > 0:
        zone_label = f" ({tg_escape(zone_name)})" if zone_name else ""
        summary += f"🚚 Delivery fee{zone_label}: ₦{delivery_fee:,.0f}\n"
    summary += f"\n💰 Total: {bold_amount(f'₦{total:,.0f}', 'telegram')}\n\nSelect payment method:"

    allowed_methods = available_payment_methods(
        order_type, restaurant_settings.get("pay_on_delivery_enabled"),
        restaurant_settings.get("paystack_enabled"),
        bool(restaurant_settings.get("bank_name") and restaurant_settings.get("account_number")),
        bool(restaurant_settings.get("paystack_subaccount_code")),
    )
    if not allowed_methods:
        await callback_query.message.answer(
            "This order type isn't available right now. Please contact the restaurant."
        )
        await state.clear()
        await callback_query.answer()
        return
    button_details = {
        "cash": ("💰 Cash at pickup" if order_type == "pickup" else "💰 Cash Payment", "pay_cash"),
        "bank": ("Bank transfer (needs screenshot)", "pay_bank"),
        "pod": ("💵 Pay on Delivery", "pay_delivery"),
        "paystack": ("💳 Pay with Card (Paystack)", "pay_paystack"),
        "transfer": ("🏦 Instant transfer", "pay_transfer"),
    }
    payment_buttons = [
        [InlineKeyboardButton(text=button_details[method][0], callback_data=button_details[method][1])]
        for method in allowed_methods
    ]
    payment_buttons.append([InlineKeyboardButton(text="🔙 Back to Cart", callback_data="view_cart")])

    keyboard = InlineKeyboardMarkup(inline_keyboard=payment_buttons)
    
    await callback_query.message.answer(
        summary,
        reply_markup=keyboard,
        parse_mode="HTML",
    )
    await callback_query.answer()

    
async def create_order_in_db(
    user_id: int | None,
    state: FSMContext,
    payment_method: str,
    customer_name: str,
    order_channel: str,
    payment_proof_reference: str | None,
    customer_contact: str | None = None,
):
    """Create an order from either Telegram or WhatsApp state.

    Caller-supplied customer data keeps this persistence layer channel-agnostic.
    """
    data = await state.get_data()
    cart = data.get("cart", {})
    restaurant_id = data.get("restaurant_id")
    table_id = data.get("table_id")
    total_price = data.get("total_price", 0)
    order_type = data.get("order_type", "dine_in")
    delivery_address = data.get("delivery_address")
    delivery_lat = data.get("delivery_lat")
    delivery_lon = data.get("delivery_lon")

    if order_type == "delivery" and not delivery_address and delivery_lat is not None and delivery_lon is not None:
        delivery_address = format_delivery_coordinates(delivery_lat, delivery_lon)
        await state.update_data(delivery_address=delivery_address)

    shortages = await validate_cart_inventory(cart, restaurant_id)
    if shortages:
        details = "; ".join(
            f"{tg_escape(item['name'])} has {item['available']} left, requested {item['requested']}"
            for item in shortages
        )
        raise ValueError(f"Insufficient stock: {details}")
    
    # Create order
    initial_payment_status = "pending"
    if payment_method == "Cash Payment":
        initial_payment_status = "confirmed"
    elif payment_method == "Bank Transfer":
        initial_payment_status = "pending"
    elif payment_method == "Pay on Delivery":
        initial_payment_status = "pending"
    elif payment_method == "Paystack":
        initial_payment_status = "pending"

    order_response = supabase.table("orders").insert({
        "restaurant_id": restaurant_id,
        "table_id": table_id,
        "telegram_user_id": user_id,
        "customer_name": customer_name,
        "customer_contact": customer_contact,
        "order_channel": order_channel,
        "total_amount": str(total_price),
        "payment_method": payment_method,
        "payment_status": initial_payment_status,
        "order_status": "pending",
        "order_type": order_type,
        "delivery_address": delivery_address if order_type == "delivery" else None,
        "delivery_lat": delivery_lat if order_type == "delivery" else None,
        "delivery_lon": delivery_lon if order_type == "delivery" else None,
        "delivery_fee": data.get("delivery_fee", 0)
    }).execute()
    
    if not order_response.data:
        raise Exception("Failed to create order")
    
    order_id = order_response.data[0]["id"]
    
    # Create order items
    order_items = []
    for cart_key, item in cart.items():
        real_menu_item_id = item.get("menu_item_id", cart_key)
        unit_price = item["price"]
        quantity = item["qty"]
        subtotal = unit_price * quantity
        
        order_items.append({
            "order_id": order_id,
            "menu_item_id": real_menu_item_id,
            "quantity": quantity,
            "unit_price": str(unit_price),
            "subtotal": str(subtotal)
        })
    
    order_items_response = supabase.table("order_items").insert(order_items).execute()

    modifier_rows = []
    for (cart_key, cart_item), inserted_row in zip(cart.items(), order_items_response.data):
        if not cart_item.get("modifiers"):
            continue
        for group_id, picks in cart_item["modifiers"].items():
            for p in picks:
                modifier_rows.append({
                    "order_item_id": inserted_row["id"],
                    "modifier_option_id": p["option_id"],
                    "quantity": p["quantity"],
                    "unit_price": p["price_delta"],
                })

    if modifier_rows:
        supabase.table("order_item_modifiers").insert(modifier_rows).execute()
    
    # If bank transfer, create payment record
    if payment_method == "Bank Transfer" and payment_proof_reference:
        supabase.table("payments").insert({
            "order_id": order_id,
            "restaurant_id": restaurant_id,
            "amount": str(total_price),
            "provider": "Bank Transfer",
            "status": "pending",
            "provider_reference": payment_proof_reference
        }).execute()
    
    return order_id, order_response.data[0]


def build_kitchen_order_text(
    order_id: str,
    data: dict,
    customer_name: str,
    customer_contact: str | None = None,
) -> str:
    """Build the shared Telegram-kitchen notification for any order channel."""
    cart = data.get("cart", {})
    total_price = data.get("total_price", 0)
    table_number = data.get("table_number", "Unknown")
    restaurant_name = data.get("restaurant_name", "Restaurant")
    order_type = data.get("order_type", "dine_in")

    if order_type == "delivery":
        delivery_lat = data.get("delivery_lat")
        delivery_lon = data.get("delivery_lon")
    location_line, payment_line = format_order_headline(
        order_type, table_number, data.get("payment_method", "Unknown"), total_price,
        data.get("delivery_address"),
    )
    order_text = f"🆕 <b>NEW ORDER #{order_short_id(order_id)}</b>\n"
    order_text += f"🏪 {tg_escape(restaurant_name)}\n"
    order_text += "─────────────────\n"
    order_text += f"{location_line}\n{payment_line}\n"
    if order_type == "delivery":
        order_text += f"📍 {tg_escape(data.get('delivery_address') or 'No address provided')}\n"
        if delivery_lat is not None and delivery_lon is not None:
            order_text += f"🗺 {format_maps_link(float(delivery_lat), float(delivery_lon))}\n"
    order_text += "─────────────────\n"
    for item in cart.values():
        picks = [
            (pick.get("name", "Option"), pick.get("quantity", 1))
            for group_picks in (item.get("modifiers") or {}).values()
            for pick in group_picks
        ]
        order_text += format_kitchen_item_line(
            item.get("name", "Item"), item.get("qty", 0), picks
        ) + "\n"

    payment_method = data.get("payment_method", "Unknown")
    delivery_fee = Decimal(str(data.get("delivery_fee") or 0))
    order_text += "─────────────────"
    order_text += f"\n💰 <b>{format_money(total_price)}</b>"
    if delivery_fee > 0:
        order_text += f" (incl. ₦{delivery_fee:,.0f} delivery)"
    order_text += f"\n⏱ {datetime.now(pytz.timezone('Africa/Lagos')).strftime('%I:%M %p').lstrip('0')}"
    if payment_method == "Bank Transfer":
        order_text += "\n⏳ Status: Pending Verification"
    order_text += f"\n👤 Customer: {tg_escape(customer_name)}"
    if customer_contact:
        order_text += f"\n📱 Contact: {tg_escape(customer_contact)}"
    return order_text


async def send_order_to_kitchen(
    bot: Bot,
    order_id: str,
    state: FSMContext,
    customer_name: str,
    customer_contact: str | None = None,
    payment_proof: object | None = None,
):
    """Send a channel-agnostic order notification to the Telegram kitchen."""
    data = await state.get_data()
    restaurant_id = data.get("restaurant_id")
    kitchen_chat_id = data.get("kitchen_chat_id")

    if not kitchen_chat_id:
        print("⚠️ No kitchen_chat_id configured for this restaurant")
        return

    # Resolve the bot that's actually a member of this restaurant's kitchen
    # chat — a restaurant may use a dedicated delivery_bot_token instead of
    # the main bot, and the kitchen group is only ever added to one of them.
    bot = delivery_bots.get(restaurant_id, bot)
    full_text = build_kitchen_order_text(order_id, data, customer_name, customer_contact)
    # Captions are capped at 1024 chars; plain text messages at 4096.
    order_text = full_text[:1024] if payment_proof else full_text
    sent_text = order_text

    # Derive controls from the persisted order state, not from the send path.
    order_state = None
    try:
        state_response = supabase.table("orders").select(
            "id, restaurant_id, order_type, order_status, payment_method, payment_status, dispatch_sent_at"
        ).eq("id", order_id).eq("restaurant_id", restaurant_id).limit(1).execute()
        order_state = state_response.data[0] if state_response.data else None
    except Exception:
        logging.exception("Failed to load order state for kitchen ticket %s", order_id)
    if not order_state:
        payment_method = data.get("payment_method", "Unknown")
        order_state = {
            "id": order_id,
            "restaurant_id": restaurant_id,
            "order_type": data.get("order_type", "dine_in"),
            "order_status": "pending",
            "payment_method": payment_method,
            "payment_status": data.get("payment_status") or (
                "pending" if payment_proof or payment_method == "Bank Transfer" else "confirmed"
            ),
        }
    keyboard = build_kitchen_keyboard(order_state)

    # Send to kitchen
    if payment_proof:
        # Bank transfer - with payment proof
        try:
            sent_message = await call_with_retry_after(
                bot.send_photo,
                kitchen_chat_id,
                photo=payment_proof,
                caption=order_text,
                reply_markup=keyboard,
            )
            if sent_message is _RETRY_AFTER_FAILED:
                raise TelegramBadRequest(method="sendPhoto", message="rate limited")
        except TelegramBadRequest:
            # The proof couldn't be attached (bad file_id, expired media, etc.),
            # but the kitchen must always receive a ticket. Fall back to the full
            # ticket as text with the same confirm/reject controls.
            logging.exception(
                "Failed to send proof photo to kitchen for order %s; falling back to text ticket",
                order_id,
            )
            sent_text = (
                full_text + "\n\nProof could not be attached, ask the customer to resend."
            )[:4096]
            sent_message = await call_with_retry_after(
                bot.send_message,
                kitchen_chat_id,
                text=sent_text,
                reply_markup=keyboard,
            )
            if sent_message is _RETRY_AFTER_FAILED:
                logging.warning("Kitchen text ticket for order %s was rate limited twice", order_id)
                return
    else:
        # Other payment methods
        print(f"DEBUG kitchen_chat_id={kitchen_chat_id!r} type={type(kitchen_chat_id)}")
        sent_message = await call_with_retry_after(
            bot.send_message,
            kitchen_chat_id,
            text=order_text,
            reply_markup=keyboard,
        )
        if sent_message is _RETRY_AFTER_FAILED:
            logging.warning("Kitchen ticket for order %s was rate limited twice", order_id)
            return

    try:
        supabase.table("orders").update({
            "kitchen_message_id": sent_message.message_id,
            "kitchen_message_text": sent_text,
        }).eq("id", order_id).eq("restaurant_id", restaurant_id).execute()
    except Exception:
        logging.exception("Failed to save kitchen message details for order %s", order_id)

    if restaurant_id:
        await refresh_kitchen_order_board(bot, restaurant_id)


@dp.callback_query(F.data.startswith("dispatch_"))
async def dispatch_to_rider_handler(callback_query: types.CallbackQuery, bot: Bot):
    """Kitchen sends a delivery order's details to the restaurant's dispatch group."""
    order_id = callback_query.data.replace("dispatch_", "")

    order = supabase.table("orders").select(
        "id, order_status, restaurant_id, customer_name, customer_contact, delivery_address, delivery_lat, delivery_lon, "
        "total_amount, order_type, dispatch_sent_at, "
        "restaurants(name, kitchen_chat_id, manager_telegram_id, dispatch_group_id)"
    ).eq("id", order_id).execute()

    if not order.data:
        await answer_callback_quietly(callback_query, "Order not found.", show_alert=True)
        return

    order_data = order.data[0]
    if not await authorize_callback(callback_query, order_data, "kitchen"):
        return
    await answer_callback_quietly(callback_query)
    if order_data.get("order_status") == "cancelled":
        await answer_callback_quietly(callback_query, "This order was cancelled.", show_alert=True)
        return
    if order_data.get("order_status") != "ready":
        await answer_callback_quietly(callback_query, "Mark the order as Ready first.", show_alert=True)
        return
    restaurant = order_data.get("restaurants") or {}
    dispatch_group_id = restaurant.get("dispatch_group_id")

    if not dispatch_group_id:
        await answer_callback_quietly(
            callback_query,
            "No dispatch group configured for this restaurant yet. Set restaurants.dispatch_group_id to enable this.",
            show_alert=True,
        )
        return

    lines = [
        f"🛵 <b>DISPATCH  #{order_short_id(order_id)}</b>",
        f"🏪 {tg_escape(restaurant.get('name', 'Restaurant'))}",
        f"👤 {tg_escape(order_data.get('customer_name') or 'Customer')}",
    ]
    if order_data.get("customer_contact"):
        lines.append(f"📱 {tg_escape(str(order_data['customer_contact']))}")
    lines.append(f"📍 {tg_escape(order_data.get('delivery_address') or 'No address provided')}")
    lat, lon = order_data.get("delivery_lat"), order_data.get("delivery_lon")
    if lat is not None and lon is not None:
        lines.append(f"🗺 {format_maps_link(float(lat), float(lon))}")
    lines.append(f"💰 {format_money(order_data.get('total_amount', 0))}")

    staff = callback_query.from_user
    claim = supabase.table("orders").update({
        "dispatch_sent_at": datetime.now(pytz.timezone("Africa/Lagos")).isoformat(),
        "dispatch_sent_by": staff.username or str(staff.id),
    }).eq("id", order_id).eq("restaurant_id", order_data["restaurant_id"]).is_("dispatch_sent_at", "null").select("id").execute()
    if not claim.data:
        refreshed = fetch_kitchen_order(order_id, order_data["restaurant_id"])
        if refreshed:
            await edit_kitchen_ticket(bot, refreshed, callback_query.message)
        await answer_callback_quietly(callback_query, "Already sent to rider", show_alert=True)
        return

    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Delivered", callback_data=f"delivered_{order_id}")]
    ])
    try:
        await bot.send_message(dispatch_group_id, text="\n".join(lines), reply_markup=keyboard)
    except Exception:
        supabase.table("orders").update({"dispatch_sent_at": None, "dispatch_sent_by": None}).eq(
            "id", order_id).eq("restaurant_id", order_data["restaurant_id"]).execute()
        await answer_callback_quietly(callback_query, "Could not send to rider. Please try again.", show_alert=True)
        return

    refreshed = fetch_kitchen_order(order_id, order_data["restaurant_id"]) or order_data
    await edit_kitchen_ticket(bot, refreshed, callback_query.message, reply_markup=build_kitchen_keyboard(refreshed))
    await answer_callback_quietly(callback_query, "Sent to dispatch ✅", show_alert=True)


@dp.callback_query(F.data.startswith("delivered_"))
async def rider_marked_delivered_handler(callback_query: types.CallbackQuery, bot: Bot):
    """Rider confirms delivery from the dispatch group, closing the order loop."""
    order_id = callback_query.data.replace("delivered_", "")

    order = supabase.table("orders").select(
        "id, telegram_user_id, customer_name, customer_contact, order_channel, restaurant_id, "
        "restaurants(whatsapp_phone_number_id, whatsapp_access_token, kitchen_chat_id, manager_telegram_id, dispatch_group_id)"
    ).eq("id", order_id).execute()
    if not order.data:
        await answer_callback_quietly(callback_query, "Order not found.", show_alert=True)
        return
    order_data = order.data[0]
    if not await authorize_callback(callback_query, order_data, "rider"):
        return
    await answer_callback_quietly(callback_query)
    delivered = supabase.table("orders").update({"order_status": "delivered"}).eq("id", order_id).eq(
        "restaurant_id", order_data["restaurant_id"]).eq("order_status", "ready").select("id").execute()
    if not delivered.data:
        await answer_callback_quietly(callback_query, "Already marked delivered", show_alert=True)
        return
    order_data["order_status"] = "delivered"

    try:
        await notify_order_customer(
            bot, order_data,
            f"✅ Hi {tg_escape(order_data.get('customer_name', 'there'))}, your order #{order_short_id(order_id)} has been delivered. Enjoy your meal!",
        )
    except ValueError:
        logging.warning("Could not notify customer of delivery for order %s (missing contact details)", order_id)

    if callback_query.message.text:
        await _edit_message_with_retry(
            bot,
            callback_query.message.chat.id,
            callback_query.message.message_id,
            text=f"{callback_query.message.text}\n\n✅ Delivered.",
            reply_markup=build_kitchen_keyboard(order_data),
        )
    await answer_callback_quietly(callback_query, "Marked delivered ✅")


# ========== ORDER CONFIRMATION & PAYMENT ==========
# ====== PAYMENT HANDLERS SECTION ======

async def get_telegram_allowed_payment_methods(state: FSMContext) -> list[str]:
    data = await state.get_data()
    restaurant_id = data.get("restaurant_id")
    if not restaurant_id:
        return []
    result = supabase.table("restaurants").select(
        "pay_on_delivery_enabled, bank_name, account_number, paystack_enabled, paystack_subaccount_code"
    ).eq("id", restaurant_id).execute()
    restaurant = result.data[0] if result.data else {}
    return available_payment_methods(
        data.get("order_type", "dine_in"), restaurant.get("pay_on_delivery_enabled"),
        restaurant.get("paystack_enabled"),
        bool(restaurant.get("bank_name") and restaurant.get("account_number")),
        bool(restaurant.get("paystack_subaccount_code")),
    )

@dp.callback_query(F.data == "pay_delivery")
async def payment_delivery(callback_query: types.CallbackQuery, state: FSMContext, bot: Bot):
    """Handle Pay on Delivery payment method"""
    if "pod" not in await get_telegram_allowed_payment_methods(state):
        await callback_query.answer("That payment method isn't available for this order.", show_alert=True)
        return
    user_id = callback_query.from_user.id

    # PRE-INSERT: a failure here means no order row exists yet, so the existing
    # "try again" message is correct.
    order_id = None
    try:
        await state.update_data(payment_method="Pay on Delivery")
        customer_name = callback_query.from_user.username or callback_query.from_user.first_name or "Customer"
        order_id, order = await create_order_in_db(
            user_id, state, "Pay on Delivery", customer_name, "telegram", None
        )
    except ValueError as e:
        await callback_query.message.answer(f"⚠️ {e}")
        await callback_query.answer()
        return
    except Exception:
        logging.exception("Order failed before insert (Pay on Delivery)")
        await callback_query.message.answer("❌ Failed to place order. Please try again.")
        await callback_query.answer()
        return

    # POST-INSERT: the order row exists. A failure in the notification/receipt
    # section must not tell the customer the order failed — log it with the order
    # id and let them know their order was received.
    try:
        # SEND TO KITCHEN
        await send_order_to_kitchen(bot, order_id, state, customer_name)

        low_stock_items = await deduct_inventory_for_order(order_id)
        data = await state.get_data()
        await send_restock_alert(bot, data.get("restaurant_id"), data.get("kitchen_chat_id"), low_stock_items)

        total_price = data.get("total_price", 0)

        await callback_query.message.answer(
            f"✅ Order placed successfully!\n"
            f"Order ID: #{order_id[:8]}\n"
            f"💰 Total: {bold_amount(f'₦{total_price:,.0f}', 'telegram')}\n"
            f"💵 Payment Method: Pay on Delivery\n\n"
            f"Please have cash ready when your order arrives.\n"
            f"Your receipt will be sent when your order is ready.\n\n"
            f"<i>Powered by Chowlin 🍽️</i>",
            parse_mode="HTML",
        )

        # Clear cart
        await state.update_data(cart={})
    except Exception:
        logging.exception("Post-insert notification failed for order %s", order_id)
        await callback_query.message.answer(
            f"✅ Your order has been received (Order ID: #{order_id[:8]}).\n"
            "We'll let you know once it's being prepared. If you don't hear from us shortly, please contact the restaurant."
        )
        try:
            await state.update_data(cart={})
        except Exception:
            logging.exception("Failed to clear cart after post-insert failure for order %s", order_id)

    await callback_query.answer()


@dp.callback_query(F.data == "pay_cash")
async def payment_cash(callback_query: types.CallbackQuery, state: FSMContext, bot: Bot):
    """Handle Cash Payment method"""
    if "cash" not in await get_telegram_allowed_payment_methods(state):
        await callback_query.answer("That payment method isn't available for this order.", show_alert=True)
        return
    user_id = callback_query.from_user.id

    # PRE-INSERT: a failure here means no order row exists yet, so the existing
    # "try again" message is correct.
    order_id = None
    try:
        await state.update_data(payment_method="Cash Payment")
        customer_name = callback_query.from_user.username or callback_query.from_user.first_name or "Customer"
        order_id, order = await create_order_in_db(
            user_id, state, "Cash Payment", customer_name, "telegram", None
        )
    except ValueError as e:
        await callback_query.message.answer(f"⚠️ {e}")
        await callback_query.answer()
        return
    except Exception:
        logging.exception("Order failed before insert (Cash Payment)")
        await callback_query.message.answer("❌ Failed to place order. Please try again.")
        await callback_query.answer()
        return

    # POST-INSERT: the order row exists. A failure in the notification/receipt
    # section must not tell the customer the order failed — log it with the order
    # id and let them know their order was received.
    try:
        # SEND TO KITCHEN
        await send_order_to_kitchen(bot, order_id, state, customer_name)

        low_stock_items = await deduct_inventory_for_order(order_id)
        data = await state.get_data()
        await send_restock_alert(bot, data.get("restaurant_id"), data.get("kitchen_chat_id"), low_stock_items)

        total_price = data.get("total_price", 0)

        await callback_query.message.answer(
            f"✅ Order placed successfully!\n"
            f"Order ID: #{order_id[:8]}\n"
            f"💰 Total: {bold_amount(f'₦{total_price:,.0f}', 'telegram')}\n"
            f"💵 Payment Method: Cash Payment\n\n"
            f"Please pay cash when collecting your order.\n"
            f"Your receipt will be sent when your order is ready.\n\n"
            f"<i>Powered by Chowlin 🍽️</i>",
            parse_mode="HTML",
        )

        # Clear cart
        await state.update_data(cart={})
    except Exception:
        logging.exception("Post-insert notification failed for order %s", order_id)
        await callback_query.message.answer(
            f"✅ Your order has been received (Order ID: #{order_id[:8]}).\n"
            "We'll let you know once it's being prepared. If you don't hear from us shortly, please contact the restaurant."
        )
        try:
            await state.update_data(cart={})
        except Exception:
            logging.exception("Failed to clear cart after post-insert failure for order %s", order_id)

    await callback_query.answer()


@dp.callback_query(F.data == "pay_paystack")
async def payment_paystack(callback_query: types.CallbackQuery, state: FSMContext):
    """Handle Paystack payment method by creating a pending order and returning a payment link."""
    data = await state.get_data()
    restaurant_id = data.get("restaurant_id")
    total_price = data.get("total_price", 0)
    restaurant = supabase.table("restaurants")\
        .select("paystack_enabled, paystack_subaccount_code")\
        .eq("id", restaurant_id)\
        .execute()

    if not restaurant.data:
        await callback_query.message.answer("⚠️ Could not load Paystack settings. Please try again later.")
        await callback_query.answer()
        return

    restaurant_data = restaurant.data[0]
    if not restaurant_data.get("paystack_enabled") or not restaurant_data.get("paystack_subaccount_code"):
        await callback_query.message.answer(
            "⚠️ Paystack is not available for this restaurant yet. "
            "Please choose another payment method or contact the restaurant."
        )
        await callback_query.answer()
        return

    try:
        await state.update_data(payment_method="Paystack")
        customer_name = callback_query.from_user.username or callback_query.from_user.first_name or "Customer"
        order_id, order = await create_order_in_db(
            callback_query.from_user.id, state, "Paystack", customer_name, "telegram", None
        )

        email = await get_paystack_email_for_user(callback_query.from_user.id)
        commission = await get_restaurant_commission_percentage(restaurant_id)
        charge = compute_paystack_charge(total_price, "card", commission)
        # Persist first: the amount sent to Paystack is asserted against this row.
        current_row, legacy_row = payment_insert_rows(
            charge, order_id, restaurant_id, restaurant_data["paystack_subaccount_code"], "card"
        )
        insert_payment_with_schema_fallback(supabase, current_row, legacy_row)
        payment_url = await create_paystack_payment_link(
            order_id,
            charge,
            email,
            restaurant_data["paystack_subaccount_code"],
            db=supabase,
            restaurant_id=restaurant_id,
            channel="telegram",
        )

        await callback_query.message.answer(
            f"✅ Your order has been created and is pending payment.\n"
            f"Order ID: #{order_id[:8]}\n"
            f"{build_payment_breakdown_text(charge, 'telegram')}\n\n"
            f"Please complete your payment using the link below:\n{payment_url}\n\n"
            f"After Paystack confirms payment, your order will be sent to the kitchen.\n\n"
            f"<i>Powered by Chowlin 🍽️</i>",
            parse_mode="HTML",
        )

        await state.update_data(cart={})
    except PaystackAmountMismatch:
        # Already logged by the assertion. No request reached Paystack.
        await cancel_pending_order(bot, order_id, telegram_user_id=callback_query.from_user.id, allow_unconfirmed_online=True)
        await callback_query.message.answer(
            "We could not start this payment. Please try another payment method."
        )
    except Exception as e:
        print(f"Paystack order error: {e}")
        await callback_query.message.answer(
            "❌ Could not create Paystack payment link. "
            "Please try again or choose another payment method."
        )

    await callback_query.answer()


@dp.callback_query(F.data == "pay_transfer")
async def payment_instant_transfer(callback_query: types.CallbackQuery, state: FSMContext):
    """Issue a Paystack Charge temporary bank account inside Telegram."""
    data = await state.get_data()
    restaurant_id = data.get("restaurant_id")
    result = supabase.table("restaurants").select(
        "id, paystack_enabled, paystack_subaccount_code"
    ).eq("id", restaurant_id).execute()
    restaurant = result.data[0] if result.data else None
    if not restaurant or not restaurant.get("paystack_enabled") or not restaurant.get("paystack_subaccount_code"):
        logging.error("Instant transfer setup failed stage=charge_creation_failed channel=telegram restaurant_id=%s order_id=%s paystack_reference=%s", restaurant_id, None, None)
        await callback_query.message.answer("Instant transfer isn't available right now, please choose another payment method")
        await callback_query.answer()
        return
    order_id = None
    reference = None
    try:
        customer_name = callback_query.from_user.username or callback_query.from_user.first_name or "Customer"
        await state.update_data(payment_method="Paystack")
        # create_order_in_db performs the authoritative inventory re-check immediately before Charge.
        order_id, order = await create_order_in_db(callback_query.from_user.id, state, "Paystack", customer_name, "telegram", None)
    except Exception:
        logging.exception("Instant transfer setup failed stage=stock_recheck_failed channel=telegram restaurant_id=%s order_id=%s paystack_reference=%s", restaurant_id, order_id, reference)
        await callback_query.message.answer("Please check your cart and try again.")
        await callback_query.answer()
        return
    amount = Decimal(str(order.get("total_amount") or data.get("total_price") or 0))
    commission = await get_restaurant_commission_percentage(restaurant_id)
    charge = compute_paystack_charge(amount, "transfer", commission)
    reference = order_id
    try:
        # Persist the amount before the Charge call so the assertion can compare.
        current_row, legacy_row = payment_insert_rows(
            charge, order_id, restaurant_id, restaurant["paystack_subaccount_code"], "transfer"
        )
        insert_payment_with_schema_fallback(supabase, current_row, legacy_row)
    except Exception:
        logging.exception("Instant transfer setup failed stage=persist_payment_failed channel=telegram restaurant_id=%s order_id=%s paystack_reference=%s", restaurant_id, order_id, reference)
        await cancel_pending_order(bot, order_id, telegram_user_id=callback_query.from_user.id, allow_unconfirmed_online=True)
        await callback_query.message.answer("Something went wrong while setting up your transfer. Please try again or choose another payment method.")
        await callback_query.answer()
        return
    try:
        details = await create_transfer_charge(
            order, restaurant, await get_paystack_email_for_user(callback_query.from_user.id),
            supabase, charge=charge,
        )
        reference = (details or {}).get("reference") or reference
    except PaystackAmountMismatch:
        # Assertion logged the ERROR; no Charge request was made.
        await cancel_pending_order(bot, order_id, telegram_user_id=callback_query.from_user.id, allow_unconfirmed_online=True)
        await callback_query.message.answer(
            "We could not start this payment. Please try another payment method."
        )
        await callback_query.answer()
        return
    except Exception:
        logging.exception("Instant transfer setup failed stage=charge_creation_failed channel=telegram restaurant_id=%s order_id=%s paystack_reference=%s", restaurant_id, order_id, reference)
        details = None
    if not details:
        logging.error("Instant transfer setup failed stage=charge_creation_failed channel=telegram restaurant_id=%s order_id=%s paystack_reference=%s", restaurant_id, order_id, reference)
        await cancel_pending_order(bot, order_id, telegram_user_id=callback_query.from_user.id, allow_unconfirmed_online=True)
        await callback_query.message.answer("Instant transfer isn't available right now, please choose another payment method")
        await callback_query.answer()
        return
    try:
        supabase.table("payments").update({
            "provider_reference": details["reference"], "paystack_reference": details["reference"],
            "account_number": details["account_number"], "account_name": details["account_name"],
            "bank_name": details["bank_name"], "expires_at": details["expires_at"],
        }).eq("order_id", order_id).eq("restaurant_id", restaurant_id).eq("channel", "transfer").execute()
    except Exception:
        logging.exception("Instant transfer setup failed stage=persist_payment_failed channel=telegram restaurant_id=%s order_id=%s paystack_reference=%s", restaurant_id, order_id, reference)
        await cancel_pending_order(bot, order_id, telegram_user_id=callback_query.from_user.id, allow_unconfirmed_online=True)
        await callback_query.message.answer("Something went wrong while setting up your transfer. Please try again or choose another payment method.")
        await callback_query.answer()
        return
    try:
        expires = datetime.fromisoformat(details["expires_at"].replace("Z", "+00:00")).astimezone(pytz.timezone("Africa/Lagos")).strftime("%I:%M %p")
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Check payment", callback_data=f"pcheck_{order_id}")
        ]])
        try:
            await callback_query.message.answer(
                f"Bank: {tg_escape(details['bank_name'])}\nAccount name: {tg_escape(details['account_name'])}\nAccount number:\n{tg_escape(details['account_number'])}\n"
                f"{build_payment_breakdown_text(charge, 'telegram')}\nExpires: {expires} WAT\n\n"
                f"Transfer the exact amount shown above. Your order is confirmed automatically once payment arrives. {transfer_customer_wording('telegram')}",
                reply_markup=keyboard,
                parse_mode="HTML",
            )
        except Exception:
            logging.exception("Instant transfer setup failed stage=send_details_failed channel=telegram restaurant_id=%s order_id=%s paystack_reference=%s", restaurant_id, order_id, reference)
            return
        await state.update_data(cart={})
    except Exception:
        logging.exception("Instant transfer setup failed stage=send_details_failed channel=telegram restaurant_id=%s order_id=%s paystack_reference=%s", restaurant_id, order_id, reference)
    finally:
        await callback_query.answer()


# One Check payment verification can take up to 12 seconds (Paystack lookup
# plus database reads). Repeat taps for the same payment are ignored instead of
# starting a second verification. This is the single handler used by the shared
# bot and every dedicated delivery bot; both webhook routes feed the same dp.
_PAYMENT_CHECK_IN_PROGRESS: set[str] = set()
_PAYMENT_CHECK_TIMEOUT = 12
_PAYMENT_CHECK_ERROR = (
    "We could not check your payment right now. Try again in a minute or send /status."
)


async def _answer_payment_check(callback_query, text: str, *, show_alert: bool = False):
    """Answer a Check payment callback; stale/duplicate queries are harmless."""
    try:
        await callback_query.answer(text, show_alert=show_alert)
    except TelegramBadRequest as exc:
        detail = str(exc).lower()
        if "query is too old" not in detail and "query id is invalid" not in detail:
            logging.warning("Check payment answer failed: %s", exc)
    except Exception:
        logging.warning("Check payment answer failed", exc_info=True)


async def _remove_check_payment_button(callback_query, tg_bot, status_text: str) -> bool:
    """Show the final status in place and drop the Check payment button.

    Goes through the shared tolerant edit helper so an already-removed button
    or a transient Telegram failure never leaves a dead control behind.
    """
    message = getattr(callback_query, "message", None)
    chat_id = getattr(getattr(message, "chat", None), "id", None)
    message_id = getattr(message, "message_id", None)
    if tg_bot is None or chat_id is None or message_id is None:
        return False
    is_photo = bool(getattr(message, "photo", None))
    base = getattr(message, "caption", None) if is_photo else getattr(message, "text", None)
    # Rebuild from the message entities, not plain text: html_text keeps the
    # bold total and re-escapes characters such as < and & in bank details.
    base_html = getattr(message, "html_text", None)
    if not isinstance(base_html, str) or not base_html:
        base_html = tg_escape(base) if base else ""
    text = f"{base_html}\n\n{status_text}" if base_html else status_text
    return await _edit_message_with_retry(
        tg_bot, chat_id, message_id, text=text, reply_markup=None,
        is_photo=is_photo, parse_mode="HTML",
    )


async def _report_check_payment_failure(callback_query, order_id: str):
    """Always leave a visible result when a Check payment verification fails."""
    message = getattr(callback_query, "message", None)
    if message is not None:
        try:
            await message.answer(_PAYMENT_CHECK_ERROR)
            return
        except Exception:
            logging.warning("Check payment failure reply failed order_id=%s", order_id, exc_info=True)
    await _answer_payment_check(callback_query, _PAYMENT_CHECK_ERROR, show_alert=True)


@dp.callback_query(F.data.startswith("pcheck_"))
async def check_instant_transfer(
    callback_query: types.CallbackQuery,
    bot: Bot | None = None,
    delivery_restaurant_id: str | None = None,
):
    # Stop the spinner before doing any I/O, then guard against repeat taps.
    await _answer_payment_check(callback_query, "Checking payment...")
    reference = (callback_query.data or "")[7:]
    if reference in _PAYMENT_CHECK_IN_PROGRESS:
        await _answer_payment_check(callback_query, "Still checking...")
        return
    _PAYMENT_CHECK_IN_PROGRESS.add(reference)
    tg_bot = bot or getattr(callback_query, "bot", None) or globals()["bot"]

    async def _run_check():
        # Supabase's client is synchronous: keep every read on this path off
        # the event loop so other customers' updates are not blocked.
        owned_query = supabase.table("orders").select(
            "id, restaurant_id, telegram_user_id"
        ).eq("id", reference).eq("order_channel", "telegram")
        if delivery_restaurant_id:
            owned_query = owned_query.eq("restaurant_id", delivery_restaurant_id)
        owned_result = await asyncio.to_thread(lambda: owned_query.execute())
        owned = owned_result.data[0] if owned_result.data else None
        if not owned:
            return "not_found", None, None, False
        # authorize_callback compares the order owner with the caller, so the
        # identity check has one home and cannot be bypassed by a caller-supplied
        # tenant. For the customer role it performs no database work.
        if not await authorize_callback(callback_query, owned, "customer"):
            return "denied", None, None, False

        def payment_query(restaurant_id):
            return supabase.table("payments").select(
                "order_id, restaurant_id, status, account_name, account_number, "
                "bank_name, amount, expires_at"
            ).eq("paystack_reference", reference).eq("restaurant_id", restaurant_id)

        payment_result = await asyncio.to_thread(
            lambda: payment_query(owned["restaurant_id"]).execute()
        )
        row = payment_result.data[0] if payment_result.data else None
        if not row:
            return "not_found", None, None, False
        if row.get("status") == "pending":
            from main import confirm_paystack_payment
            await confirm_paystack_payment(reference, "telegram_status")
            refreshed = await asyncio.to_thread(
                lambda: payment_query(row["restaurant_id"]).execute()
            )
            row = refreshed.data[0] if refreshed.data else row
        final = row.get("status") in {"confirmed", "rejected", "expired", "cancelled"}
        current_result = await asyncio.to_thread(lambda: supabase.table("orders").select(
            "id, restaurant_id, order_status, order_type, dispatch_sent_at, payment_method, payment_status"
        ).eq("id", row["order_id"]).eq("restaurant_id", row["restaurant_id"]).eq(
            "telegram_user_id", callback_query.from_user.id
        ).eq("order_channel", "telegram").execute())
        current = current_result.data[0] if current_result.data else {}
        return "ok", current, row, final

    try:
        try:
            outcome, current, row, final = await asyncio.wait_for(
                _run_check(), timeout=_PAYMENT_CHECK_TIMEOUT
            )
        except asyncio.TimeoutError:
            raise TimeoutError(f"check exceeded {_PAYMENT_CHECK_TIMEOUT}s")
        if outcome == "denied":
            return
        if outcome == "not_found":
            await _answer_payment_check(
                callback_query, "We couldn't find this transfer.", show_alert=True
            )
            return
        answer = build_order_status_text(current, row, "telegram")
        if final:
            await _remove_check_payment_button(callback_query, tg_bot, answer)
        # Callback alerts are plain text: no <b> tags or HTML entities there.
        plain_answer = build_order_status_text(current, row, "plain")
        await _answer_payment_check(callback_query, plain_answer, show_alert=True)
    except Exception as exc:
        logging.warning("Check payment failed order_id=%s error=%s", reference, type(exc).__name__)
        await _report_check_payment_failure(callback_query, reference)
    finally:
        _PAYMENT_CHECK_IN_PROGRESS.discard(reference)


@dp.callback_query(F.data.startswith("psaccept_"))
async def accept_paystack_mismatch(callback_query: types.CallbackQuery):
    """Manager/kitchen accepts a claimed Paystack amount mismatch exactly once."""
    reference = (callback_query.data or "")[9:]
    context = await _callback_payment_context(reference)
    if not await authorize_callback(callback_query, context, "manager"):
        return
    try:
        await callback_query.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass
    from main import accept_paystack_mismatch as accept_review
    result = await accept_review(reference)
    if result.get("status") == "ok":
        await callback_query.answer("Payment accepted; order sent to preparation.")
    else:
        await callback_query.answer("This review was already handled.", show_alert=True)


@dp.callback_query(F.data.startswith("psmrefund_"))
async def refund_paystack_mismatch(callback_query: types.CallbackQuery):
    """Refund the actual Paystack receipt after atomically claiming its review."""
    payload = (callback_query.data or "")[10:]
    reference, _, received_kobo = payload.rpartition("_")
    payment_result = supabase.table("payments").select(
        "order_id, restaurant_id, status, orders(telegram_user_id, customer_contact, order_channel)"
    ).eq("paystack_reference", reference).execute()
    payment = payment_result.data[0] if payment_result.data else None
    context = await _callback_payment_context(reference)
    if not await authorize_callback(callback_query, context, "manager"):
        return
    try:
        received_amount = Decimal(received_kobo) / 100
    except Exception:
        await callback_query.answer("Refund amount is invalid; use the Paystack dashboard.", show_alert=True)
        return
    try:
        await callback_query.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass
    if not payment or payment.get("status") != "needs_review":
        await callback_query.answer("This review was already handled.", show_alert=True)
        return
    from main import refund_paystack_payment
    result = await refund_paystack_payment(reference, received_amount)
    if result.get("status") != "ok":
        await callback_query.answer("Refund could not be started. Refund it from the Paystack dashboard.", show_alert=True)
        return
    order = payment.get("orders") or {}
    outcome = await cancel_pending_order(
        bot, payment["order_id"], telegram_user_id=order.get("telegram_user_id"),
        customer_contact=order.get("customer_contact"), restaurant_id=payment.get("restaurant_id"),
        allow_unconfirmed_online=True,
    )
    if outcome.get("result") == "cancelled":
        await callback_query.answer("Refund initiated and order cancelled.")
    else:
        await callback_query.answer("Refund initiated; order cancellation needs review.", show_alert=True)


@dp.callback_query(F.data.startswith("psrefund_"))
async def refund_late_paystack_payment(callback_query: types.CallbackQuery):
    """Late-payment refund (manager); helper is idempotent."""
    reference = (callback_query.data or "")[9:]
    context = await _callback_payment_context(reference)
    if not await authorize_callback(callback_query, context, "manager"):
        return
    from main import refund_paystack_payment
    result = await refund_paystack_payment(reference)
    if result.get("status") == "ok":
        await callback_query.message.edit_reply_markup(reply_markup=None)
        await callback_query.answer("Refund initiated.")
    else:
        await callback_query.answer("Refund was already handled or could not be started.", show_alert=True)


async def _remove_alert_buttons(callback_query):
    """Strip a staff alert's buttons; a stale or already-edited alert is fine."""
    try:
        await callback_query.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest as exc:
        if not _is_message_not_modified(exc):
            logging.warning("Staff alert button removal failed", exc_info=True)
    except Exception:
        logging.warning("Staff alert button removal failed", exc_info=True)


@dp.callback_query(F.data.startswith("pslaterefund_"))
async def refund_late_payment_alert(callback_query: types.CallbackQuery):
    """Manager refunds a charge that arrived after its order expired."""
    reference = (callback_query.data or "")[13:]
    context = await _callback_payment_context(reference)
    if not await authorize_callback(callback_query, context, "manager"):
        return
    await _remove_alert_buttons(callback_query)
    payment = supabase.table("payments").select(
        "charged_amount, amount, restaurant_id"
    ).eq("paystack_reference", reference).eq("status", "late_payment").limit(1).execute()
    row = payment.data[0] if payment.data else {}
    amount = Decimal(str(row.get("charged_amount") or row.get("amount") or 0))
    notice = (
        f"Your payment arrived after your order expired. A refund of ₦{amount:,.0f} "
        "has been initiated. It can take a few business days."
    )
    from main import refund_paystack_payment
    result = await refund_paystack_payment(
        reference, amount=amount, customer_message=notice, expected_status="late_payment"
    )
    if result.get("status") == "ok":
        await callback_query.answer("Refund initiated.")
    elif result.get("status") == "failed":
        await callback_query.answer(
            "Refund could not be started. Please refund this transaction from the Paystack dashboard.",
            show_alert=True,
        )
    else:
        await callback_query.answer("This alert was already handled.", show_alert=True)


@dp.callback_query(F.data.startswith("pslatedismiss_"))
async def dismiss_late_payment_alert(callback_query: types.CallbackQuery):
    """Manager dismisses a late-payment alert without moving any money."""
    reference = (callback_query.data or "")[14:]
    context = await _callback_payment_context(reference)
    if not await authorize_callback(callback_query, context, "manager"):
        return
    await _remove_alert_buttons(callback_query)
    claimed = supabase.table("payments").update(
        {"status": "reviewed"}
    ).eq("paystack_reference", reference).eq("status", "late_payment").select("order_id").execute()
    if claimed.data:
        await callback_query.answer("Marked reviewed.")
    else:
        await callback_query.answer("This alert was already handled.", show_alert=True)


@dp.callback_query(F.data.startswith("psfulfil_"))
async def fulfil_stock_conflict(callback_query: types.CallbackQuery):
    """Kitchen accepts a stock-conflicted order once and releases it normally."""
    reference = (callback_query.data or "")[9:]
    context = await _callback_payment_context(reference)
    if not await authorize_callback(callback_query, context, "kitchen"):
        return
    await _remove_alert_buttons(callback_query)
    claimed = supabase.table("payments").update({
        "status": "confirmed", "refund_reference": None,
    }).eq("paystack_reference", reference).eq("status", "needs_review").eq(
        "refund_reference", "stock_conflict"
    ).select("order_id").execute()
    if not claimed.data:
        await answer_callback_quietly(callback_query, "This conflict was already handled.", show_alert=True)
        return
    from main import run_post_confirmation_flow
    await run_post_confirmation_flow(claimed.data[0]["order_id"])
    await answer_callback_quietly(callback_query, "Order sent to the kitchen.")


@dp.callback_query(F.data.startswith("psfullrefund_"))
async def full_refund_stock_conflict(callback_query: types.CallbackQuery):
    """Manager refunds a stock-conflicted order and cancels it once."""
    reference = (callback_query.data or "")[13:]
    context = await _callback_payment_context(reference)
    if not await authorize_callback(callback_query, context, "manager"):
        return
    await _remove_alert_buttons(callback_query)
    payment = supabase.table("payments").select(
        "charged_amount, amount, order_id, restaurant_id"
    ).eq("paystack_reference", reference).eq("status", "needs_review").eq(
        "refund_reference", "stock_conflict"
    ).limit(1).execute()
    row = payment.data[0] if payment.data else None
    if not row:
        await answer_callback_quietly(callback_query, "This conflict was already handled.", show_alert=True)
        return
    order_result = supabase.table("orders").select(
        "id, restaurant_id, telegram_user_id, customer_contact, order_channel, customer_name"
    ).eq("id", row.get("order_id")).eq("restaurant_id", row.get("restaurant_id")).limit(1).execute()
    order_data = order_result.data[0] if order_result.data else {}
    amount = Decimal(str(row.get("charged_amount") or row.get("amount") or 0))
    notice = (
        f"An item in your order ran out. A refund of ₦{amount:,.0f} has been initiated. "
        f"It can take a few business days. "
        f"{transfer_customer_wording(order_data.get('order_channel') or 'telegram', 'restart')}"
    )
    from main import get_bot_for_order, refund_paystack_payment
    result = await refund_paystack_payment(
        reference, amount=amount, customer_message=notice,
        expected_status="needs_review", expected_marker="stock_conflict",
    )
    if result.get("status") != "ok":
        await answer_callback_quietly(
            callback_query,
            "Refund could not be started. Please refund from the Paystack dashboard.",
            show_alert=True,
        )
        return
    target_bot = await get_bot_for_order(order_data)
    if order_data.get("telegram_user_id"):
        await cancel_pending_order(
            target_bot, row["order_id"], telegram_user_id=order_data["telegram_user_id"],
            restaurant_id=row.get("restaurant_id"), allow_confirmed_online=True,
        )
    else:
        await cancel_pending_order(
            target_bot, row["order_id"], customer_contact=order_data.get("customer_contact"),
            restaurant_id=row.get("restaurant_id"), allow_confirmed_online=True,
        )
    await answer_callback_quietly(callback_query, "Order cancelled and refund initiated.")


@dp.callback_query(F.data == "pay_bank")
async def payment_bank(callback_query: types.CallbackQuery, state: FSMContext):
    """Handle Bank Transfer - Show bank details first"""
    data = await state.get_data()
    total_price = data.get("total_price", 0)
    restaurant_id = data.get("restaurant_id")
    
    # Get restaurant bank details FROM DATABASE
    restaurant = supabase.table("restaurants")\
        .select("name, phone, bank_name, account_number, account_name")\
        .eq("id", restaurant_id)\
        .execute()
    
    if not restaurant.data:
        await callback_query.message.answer("Error loading payment details. Please contact staff.")
        await callback_query.answer()
        return
    
    restaurant_info = restaurant.data[0]
    
    # Check if bank details are configured
    if not restaurant_info.get("bank_name") or not restaurant_info.get("account_number"):
        await callback_query.message.answer(
            "⚠️ Bank transfer is not available at this restaurant.\n"
            "Please choose another payment method."
        )
        await callback_query.answer()
        return
    
    await state.set_state(OrderStates.waiting_for_payment_proof)
    await state.update_data(payment_method="Bank Transfer")
    
    bank_details = (
        f"🏦 <b>Bank Transfer Details</b>\n\n"
        f"💰 Amount: {bold_amount(f'₦{total_price:,.0f}', 'telegram')}\n\n"
        f"<b>Account Details:</b>\n"
        f"Bank: {tg_escape(restaurant_info['bank_name'])}\n"
        f"Account Number: {tg_escape(restaurant_info['account_number'])}\n"
        f"Account Name: {tg_escape(restaurant_info['account_name'])}\n\n"
        "📸 After paying, send a photo of your transfer receipt in this chat. "
        "The restaurant will confirm it manually, which can take a few minutes."
    )
    
    await callback_query.message.answer(bank_details, parse_mode="HTML")
    await callback_query.answer()


def is_valid_proof_message(message: types.Message) -> bool:
    """Pure: True if the message carries a photo or an image document we can forward as proof.

    Accepts ``message.photo`` (any size present; callers pick the largest) or a
    document whose ``mime_type`` starts with ``image/``. Text, stickers, voice
    notes, videos and PDFs are rejected so we never try to send a non-image as a
    kitchen proof photo.
    """
    if message.photo:
        return True
    document = message.document
    if document is not None:
        mime_type = document.mime_type or ""
        if mime_type.startswith("image/"):
            return True
    return False


@dp.message(OrderStates.waiting_for_payment_proof)
async def receive_payment_proof(message: types.Message, state: FSMContext, bot: Bot):
    """Handle payment proof screenshot for bank transfer.

    Accepts only a photo or an image document; anything else re-prompts and
    keeps the FSM state so no order is created for an invalid proof.
    """
    if not is_valid_proof_message(message):
        await message.answer("Please send a photo of your transfer receipt.")
        return  # keep FSM state

    if message.photo:
        file_id = message.photo[-1].file_id  # largest size
    else:
        file_id = message.document.file_id
    user_id = message.from_user.id

    # PRE-INSERT: a failure here means no order row exists yet, so the existing
    # "try again" message is correct.
    order_id = None
    try:
        customer_name = message.from_user.username or message.from_user.first_name or "Customer"
        order_id, order = await create_order_in_db(
            user_id, state, "Bank Transfer", customer_name, "telegram", file_id,
        )
    except ValueError as e:
        await message.answer(f"⚠️ {e}")
        return
    except Exception:
        logging.exception("Order failed before insert (Bank Transfer proof)")
        await message.answer("❌ Failed to place order. Please try again.")
        return

    # POST-INSERT: the order row exists. A failure in the notification/receipt
    # section must not tell the customer the order failed — log it with the order
    # id and let them know their order was received.
    try:
        data = await state.get_data()
        total_price = data.get("total_price", 0)

        # SEND TO KITCHEN with payment proof
        await send_order_to_kitchen(bot, order_id, state, customer_name, payment_proof=file_id)

        await message.answer(
            f"✅ Order placed successfully!\n"
            f"Order ID: #{order_id[:8]}\n"
            f"💰 Total: {bold_amount(f'₦{total_price:,.0f}', 'telegram')}\n"
            f"💳 Payment Method: Bank Transfer\n\n"
            f"Your payment proof has been received and is being verified. "
            f"You will be notified once confirmed.\n"
            f"📄 Receipt will be sent after payment confirmation.\n\n"
            f"<i>Powered by Chowlin 🍽️</i>",
            parse_mode="HTML",
        )

        # Clear cart and state
        await state.update_data(cart={})
        await state.clear()
    except Exception:
        logging.exception("Post-insert notification failed for order %s", order_id)
        await message.answer(
            f"✅ Your order has been received (Order ID: #{order_id[:8]}).\n"
            "We're verifying your payment. If you don't hear from us shortly, "
            "please contact the restaurant."
        )
        try:
            await state.update_data(cart={})
            await state.clear()
        except Exception:
            logging.exception("Failed to clear state after post-insert failure for order %s", order_id)


# ========== KITCHEN CALLBACKS ==========

async def notify_order_customer(bot: Bot, order: dict, message: str) -> None:
    """Deliver an update through the channel that created the order."""
    if order.get("order_channel") == "whatsapp":
        restaurant = order.get("restaurants") or {}
        contact = order.get("customer_contact")
        phone_number_id = restaurant.get("whatsapp_phone_number_id")
        token = restaurant.get("whatsapp_access_token")
        if not (contact and phone_number_id and token):
            raise ValueError("WhatsApp notification details are missing for this order")
        from whatsapp import send_text
        await send_text(phone_number_id, token, contact, message + "\n\nReply MENU for options.")
    elif order.get("telegram_user_id"):
        user_id = order["telegram_user_id"]
        if await is_staff(supabase, user_id=user_id):
            logging.info(
                "Skipping customer notification for staff telegram_user_id=%s order_id=%s",
                user_id, order.get("id"),
            )
            return
        await bot.send_message(user_id, message, parse_mode="HTML")
    else:
        raise ValueError("Customer notification details are missing for this order")


_RETRY_AFTER_FAILED = object()


async def call_with_retry_after(func, *args, **kwargs):
    """Call a Telegram API method, retrying once after ``TelegramRetryAfter``.

    Returns ``_RETRY_AFTER_FAILED`` when the second attempt is still rate
    limited. Other exceptions are re-raised so existing callers keep their
    current error handling.
    """
    try:
        return await func(*args, **kwargs)
    except TelegramRetryAfter as exc:
        wait = min(max(float(exc.retry_after or 0), 0), 10)
        logging.warning("Telegram rate limit hit; retrying once in %ss", wait)
        await asyncio.sleep(wait)
        try:
            return await func(*args, **kwargs)
        except TelegramRetryAfter:
            logging.warning("Telegram rate limit persisted after one retry", exc_info=True)
            return _RETRY_AFTER_FAILED


async def answer_callback_quietly(callback_query, text: str | None = None, show_alert: bool = False):
    """Acknowledge a callback immediately; stale/duplicate answers are harmless."""
    try:
        await callback_query.answer(text=text, show_alert=show_alert)
    except TelegramBadRequest as exc:
        detail = str(exc).lower()
        if "query is too old" in detail or "query id is invalid" in detail:
            return
        logging.warning("Callback answer failed: %s", exc)
    except Exception:
        logging.warning("Callback answer failed", exc_info=True)


_KEEP_TICKET_KEYBOARD = object()


def _is_message_not_modified(exc: Exception) -> bool:
    return "message is not modified" in str(exc).lower()


async def _edit_message_with_retry(
    bot: Bot,
    chat_id,
    message_id,
    *,
    text: str,
    reply_markup=None,
    is_photo: bool = False,
    parse_mode: str | None = None,
) -> bool:
    """Edit one message, retrying once on timeout/network/rate-limit errors."""
    last_error: Exception | None = None
    for attempt in range(2):
        try:
            if is_photo:
                await bot.edit_message_caption(
                    chat_id=chat_id,
                    message_id=message_id,
                    caption=text,
                    reply_markup=reply_markup,
                    **({"parse_mode": parse_mode} if parse_mode else {}),
                )
            else:
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    text=text,
                    reply_markup=reply_markup,
                    **({"parse_mode": parse_mode} if parse_mode else {}),
                )
            return True
        except TelegramRetryAfter as exc:
            last_error = exc
            if attempt == 0:
                await asyncio.sleep(min(max(float(exc.retry_after), 0), 10))
                continue
        except TelegramBadRequest as exc:
            if _is_message_not_modified(exc):
                return True
            last_error = exc
            break
        except (TelegramNetworkError, asyncio.TimeoutError, TimeoutError, aiohttp.ClientError) as exc:
            last_error = exc
            if attempt == 0:
                continue
        except Exception as exc:
            last_error = exc
            break
    logging.warning("Kitchen ticket edit failed (message_id=%s): %s", message_id, last_error)
    return False


async def edit_kitchen_ticket(
    bot: Bot,
    order: dict,
    message,
    *,
    append_text: str | None = None,
    reply_markup=_KEEP_TICKET_KEYBOARD,
    payment: dict | None = None,
) -> bool:
    """Edit a kitchen ticket, then post a fresh ticket if the edit cannot succeed.

    The fresh ticket is the safety net for Telegram hangs: staff must always be
    left with a message whose buttons match the order's current state.
    """
    is_photo = bool(getattr(message, "photo", None)) if message is not None else False
    base_text = None
    if message is not None:
        base_text = getattr(message, "caption", None) if is_photo else getattr(message, "text", None)
    if not base_text:
        base_text = order.get("kitchen_message_text") or format_kitchen_ticket_text(order)
    text = f"{base_text}{append_text or ''}"
    keyboard = (
        build_kitchen_keyboard(order, payment)
        if reply_markup is _KEEP_TICKET_KEYBOARD
        else reply_markup
    )

    chat_id = getattr(getattr(message, "chat", None), "id", None)
    message_id = getattr(message, "message_id", None)
    edited = False
    if chat_id is not None and message_id is not None:
        edited = await _edit_message_with_retry(
            bot,
            chat_id,
            message_id,
            text=text,
            reply_markup=keyboard,
            is_photo=is_photo,
        )

    if not edited:
        logging.warning(
            "Kitchen ticket could not be edited for order %s; posting a fresh ticket",
            order.get("id"),
        )
        fallback_chat_id = (order.get("restaurants") or {}).get("kitchen_chat_id") or chat_id
        await send_fresh_kitchen_ticket(
            bot, order, chat_id=fallback_chat_id, payment=payment
        )
    return edited


def normalize_order_reference(raw) -> str | None:
    """Normalize '#9a15' / '9A15' to a short-id token, or None when invalid."""
    token = re.sub(r"[\s#]", "", str(raw or "")).upper()
    if not re.fullmatch(r"[0-9A-F]{1,8}", token):
        return None
    return token


def resolve_staff_restaurant(chat_id, user_id) -> dict | None:
    """Resolve the tenant owning this kitchen chat, falling back to its manager."""
    response = supabase.table("restaurants").select(
        "id, name, kitchen_chat_id, manager_telegram_id"
    ).eq("kitchen_chat_id", chat_id).limit(1).execute()
    if response.data:
        return response.data[0]
    if user_id is not None:
        response = supabase.table("restaurants").select(
            "id, name, kitchen_chat_id, manager_telegram_id"
        ).eq("manager_telegram_id", user_id).limit(1).execute()
        if response.data:
            return response.data[0]
    return None


def find_orders_by_short_id(restaurant_id: str, token: str, scan_limit: int = 500) -> list[dict]:
    """Find orders whose short id matches, strictly inside one restaurant."""
    response = supabase.table("orders").select(
        "id, order_status, payment_method, payment_status, order_type, created_at"
    ).eq("restaurant_id", restaurant_id).order(
        "created_at", desc=True
    ).limit(scan_limit).execute()
    return [
        order for order in (response.data or [])
        if order_short_id(order.get("id") or "") == token
    ]

@dp.callback_query(F.data.startswith("confirm_pay_"))
async def confirm_payment_handler(callback_query: types.CallbackQuery, bot: Bot):
    """Kitchen confirms payment for bank transfer"""
    order_id = callback_query.data.replace("confirm_pay_", "")

    order = fetch_kitchen_order(order_id)
    if not order:
        await answer_callback_quietly(callback_query, "Order not found.", show_alert=True)
        return
    if not await authorize_callback(callback_query, order, "kitchen"):
        return
    await answer_callback_quietly(callback_query)
    restaurant_id = order.get("restaurant_id")

    # Update payment status in payments table
    supabase.table("payments")\
        .update({"status": "confirmed"})\
        .eq("order_id", order_id)\
        .eq("restaurant_id", restaurant_id)\
        .execute()

    # Update order payment status
    supabase.table("orders")\
        .update({"payment_status": "confirmed"})\
        .eq("id", order_id)\
        .eq("restaurant_id", restaurant_id)\
        .execute()
    order["payment_status"] = "confirmed"

    kitchen_chat_id = (order.get("restaurants") or {}).get("kitchen_chat_id")
    low_stock_items = await deduct_inventory_for_order(order_id)
    await send_restock_alert(bot, restaurant_id, kitchen_chat_id, low_stock_items)

    try:
        await notify_order_customer(
            bot, order,
            f"✅ Your payment has been verified!\n"
            f"Order #{order_short_id(order_id)} has been sent to the kitchen. 🍳"
        )
        await send_order_receipt(bot, order, order_id)
    except Exception:
        logging.exception("Failed to notify customer after payment confirmation for order %s", order_id)

    await edit_kitchen_ticket(
        bot, order, callback_query.message, append_text="\n\n✅ PAYMENT CONFIRMED ✅"
    )

    if restaurant_id:
        await refresh_kitchen_order_board(bot, restaurant_id)

    await answer_callback_quietly(callback_query, "✅ Payment confirmed!")


@dp.callback_query(F.data.startswith("reject_pay_"))
async def reject_payment_handler(callback_query: types.CallbackQuery, bot: Bot):
    """Kitchen rejects payment"""
    order_id = callback_query.data.replace("reject_pay_", "")

    order = fetch_kitchen_order(order_id)
    if not order:
        await answer_callback_quietly(callback_query, "Order not found.", show_alert=True)
        return
    if not await authorize_callback(callback_query, order, "kitchen"):
        return
    await answer_callback_quietly(callback_query)
    restaurant_id = order.get("restaurant_id")

    # Update payment status
    supabase.table("payments")\
        .update({"status": "rejected"})\
        .eq("order_id", order_id)\
        .eq("restaurant_id", restaurant_id)\
        .execute()

    # Update order payment status
    supabase.table("orders")\
        .update({"payment_status": "rejected"})\
        .eq("id", order_id)\
        .eq("restaurant_id", restaurant_id)\
        .execute()
    order["payment_status"] = "rejected"

    try:
        await notify_order_customer(
            bot, order,
            f"❌ Your payment for Order #{order_short_id(order_id)} could not be verified.\n"
            f"Please contact us or submit a new payment proof."
        )
    except Exception:
        logging.exception("Failed to notify customer after payment rejection for order %s", order_id)

    await edit_kitchen_ticket(
        bot, order, callback_query.message, append_text="\n\n❌ PAYMENT REJECTED ❌"
    )

    if restaurant_id:
        await refresh_kitchen_order_board(bot, restaurant_id)

    await answer_callback_quietly(callback_query, "❌ Payment rejected!")


@dp.callback_query(F.data.startswith("preparing_"))
async def handle_preparing(callback_query: types.CallbackQuery, bot: Bot):
    order_id = callback_query.data.replace("preparing_", "")

    order = fetch_kitchen_order(order_id)
    if not order:
        await answer_callback_quietly(callback_query, "Order not found.", show_alert=True)
        return
    if not await authorize_callback(callback_query, order, "kitchen"):
        return
    await answer_callback_quietly(callback_query)
    restaurant_id = order.get("restaurant_id")
    status = order.get("order_status")

    if status == "cancelled":
        await edit_kitchen_ticket(bot, order, callback_query.message, reply_markup=None)
        await answer_callback_quietly(callback_query, "This order was cancelled.", show_alert=True)
        return

    if status in {"preparing", "ready", "delivered"}:
        # Idempotent tap: re-render the controls for the current state only.
        await edit_kitchen_ticket(bot, order, callback_query.message)
        note = {
            "preparing": "Already marked preparing",
            "ready": "Already marked ready",
            "delivered": "Already delivered",
        }.get(status)
        await answer_callback_quietly(callback_query, note)
        return

    if not claim_order_status(order_id, restaurant_id, "preparing", {"pending", "received"}):
        refreshed = fetch_kitchen_order(order_id, restaurant_id)
        if refreshed:
            await edit_kitchen_ticket(bot, refreshed, callback_query.message)
            note = {
                "preparing": "Already marked preparing",
                "ready": "Already marked ready",
                "delivered": "Already delivered",
                "cancelled": "This order was cancelled.",
            }.get(refreshed.get("order_status"), "Already updated")
            await answer_callback_quietly(callback_query, note)
        else:
            await answer_callback_quietly(callback_query, "Order not found.", show_alert=True)
        return

    order["order_status"] = "preparing"
    try:
        await notify_order_customer(
            bot, order,
            f"🍳 Your order #{order_short_id(order_id)} is now being prepared!"
        )
    except Exception:
        logging.exception("Failed to notify customer that order %s is preparing", order_id)

    await refresh_kitchen_order_board(bot, restaurant_id)
    await edit_kitchen_ticket(
        bot, order, callback_query.message, append_text="\n\n🍳 Order marked as preparing."
    )
    await answer_callback_quietly(callback_query, "Marked as preparing!")


@dp.callback_query(F.data.startswith("ready_"))

async def handle_ready(callback_query: CallbackQuery, bot: Bot):
    """Kitchen marks order as ready"""
    order_id = callback_query.data.replace("ready_", "")

    order = fetch_kitchen_order(order_id)
    if not order:
        await answer_callback_quietly(callback_query, "Order not found.", show_alert=True)
        return
    if not await authorize_callback(callback_query, order, "kitchen"):
        return
    await answer_callback_quietly(callback_query)
    restaurant_id = order.get("restaurant_id")
    status = order.get("order_status")

    if status == "cancelled":
        await edit_kitchen_ticket(bot, order, callback_query.message, reply_markup=None)
        await answer_callback_quietly(callback_query, "This order was cancelled.", show_alert=True)
        return

    if status in {"ready", "delivered"}:
        # Never move an order backwards or re-fire notifications.
        await edit_kitchen_ticket(bot, order, callback_query.message)
        note = "Already marked ready" if status == "ready" else "Already delivered"
        await answer_callback_quietly(callback_query, note)
        return

    # Update only an order that has not already advanced or been cancelled.
    if not claim_order_status(order_id, restaurant_id, "ready", {"pending", "received", "preparing"}):
        refreshed = fetch_kitchen_order(order_id, restaurant_id)
        if refreshed:
            await edit_kitchen_ticket(bot, refreshed, callback_query.message)
            note = {
                "ready": "Already marked ready",
                "delivered": "Already delivered",
                "cancelled": "This order was cancelled.",
            }.get(refreshed.get("order_status"), "Already updated")
            await answer_callback_quietly(callback_query, note)
        else:
            await answer_callback_quietly(callback_query, "Order not found.", show_alert=True)
        return

    order["order_status"] = "ready"
    customer_name = tg_escape(order.get("customer_name") or "Customer")
    order_type = order.get("order_type", "dine_in")

    if order_type == "dine_in":
        ready_message = f"✅ Hi {customer_name}, your order #{order_short_id(order_id)} is ready! Your waiter will bring it to your table shortly."
    elif order_type == "delivery":
        ready_message = f"✅ Hi {customer_name}, your order #{order_short_id(order_id)} is ready and on its way to you! 🛵"
    else:  # pickup
        ready_message = f"✅ Hi {customer_name}, your order #{order_short_id(order_id)} is ready for collection! Please come pick it up at the counter."

    try:
        await notify_order_customer(bot, order, ready_message)
        if order.get("payment_method") in HELD_RECEIPT_METHODS:
            try:
                await send_order_receipt(bot, order, order_id, release=True)
            except Exception:
                logging.exception("Failed to release ready receipt for order %s", order_id)
    except Exception:
        logging.exception("Failed to notify customer that order %s is ready", order_id)

    await refresh_kitchen_order_board(bot, restaurant_id)
    await edit_kitchen_ticket(
        bot, order, callback_query.message,
        append_text="\n\n🍽️ Order marked as ready. Customer notified.",
    )
    await answer_callback_quietly(callback_query, "Done!")

@dp.message(Command("cancel"))
async def cancel_order(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer("❌ Session cancelled. Scan QR code to start a new order.")


# ========== ORDER HISTORY ==========

@dp.message(Command("history"))
async def order_history(message: types.Message, state: FSMContext):
    user_id = message.from_user.id

    orders = supabase.table("orders")\
        .select("id, restaurant_id, order_channel, payment_method, created_at, total_amount, order_status, payment_status, order_type, order_items(quantity, menu_items(name, price)), restaurants(name), restaurant_tables(table_number)")\
        .eq("telegram_user_id", user_id)\
        .order("created_at", desc=True)\
        .limit(5)\
        .execute()

    if not orders.data:
        await message.answer(
            "📭 You have no previous orders.\n\n"
            "Scan a restaurant QR code to start ordering!"
        )
        return

    emoji_map = {
        "pending": "⏳",
        "preparing": "🍳",
        "ready": "✅",
        "completed": "🎉",
        "cancelled": "❌"
    }

    for order in orders.data:
        order_id = order["id"]
        short_id = order_id[:8]
        date = datetime.fromisoformat(order["created_at"].replace('Z', '+00:00'))
        date_str = date.strftime("%d %b %Y, %I:%M %p")
        total = float(order["total_amount"])
        restaurant = tg_escape(order["restaurants"]["name"]) if order.get("restaurants") else "Unknown"
        table = tg_escape(order["restaurant_tables"]["table_number"]) if order.get("restaurant_tables") else "—"

        raw_status = order.get("order_status", "pending")
        raw_payment = order.get("payment_status", "pending")
        status_emoji = emoji_map.get(raw_status.lower(), "📦")
        status = raw_status.capitalize()
        payment = raw_payment.capitalize()

        # Build items text
        items_text = ""
        for oi in order.get("order_items", []):
            mi = oi.get("menu_items")
            if mi:
                items_text += f"   • {oi['quantity']}x {tg_escape(mi['name'])} — ₦{float(mi['price']):,.0f}\n"

        text = (
            f"{status_emoji} <b>Order #{short_id}</b>\n"
            f"🏪 {restaurant} | 🪑 Table {table}\n"
            f"📅 {date_str}\n\n"
            f"{items_text}\n"
            f"💰 ₦{total:,.0f} | {status} | Payment: {payment}"
        )

        # Reorder button sits directly under each order card
        keyboard_rows = [[InlineKeyboardButton(
            text="🔄 Reorder these items",
            callback_data=f"reorder_{order_id}"
        )]]
        if (
            order.get("order_channel") == "telegram"
            and can_self_cancel(order)
        ):
            keyboard_rows.append([InlineKeyboardButton(
                text="❌ Cancel order",
                callback_data=f"tcx_{order_id}",
            )])
        keyboard = InlineKeyboardMarkup(inline_keyboard=keyboard_rows)

        await message.answer(text, reply_markup=keyboard)


@dp.message(Command("cancel_order"))
async def cancel_order_command(message: types.Message):
    orders = supabase.table("orders").select(
        "id, restaurant_id, order_status, payment_method, total_amount, created_at"
    ).eq("telegram_user_id", message.from_user.id).eq(
        "order_channel", "telegram"
    ).eq("order_status", "pending").in_(
        "payment_method", ["Cash Payment", "Pay on Delivery"]
    ).order("created_at", desc=True).limit(5).execute()
    if not orders.data:
        await message.answer("You have no pending orders that can be cancelled.")
        return
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=f"❌ Cancel order #{str(order.get('id') or '')[:8]}",
            callback_data=f"tcx_{order.get('id')}",
        )]
        for order in orders.data
    ])
    await message.answer("Choose a pending order to cancel:", reply_markup=keyboard)


@dp.callback_query(F.data.startswith("tcx_"))
async def begin_telegram_order_cancellation(callback_query: types.CallbackQuery):
    order_id = callback_query.data[len("tcx_"):]
    result = supabase.table("orders").select(
        "id, restaurant_id, order_status, payment_method, order_channel"
    ).eq("id", order_id).eq(
        "telegram_user_id", callback_query.from_user.id
    ).eq("order_channel", "telegram").execute()
    order = result.data[0] if result.data else {}
    if not await authorize_callback(callback_query, order, "customer"):
        return
    if not order or not can_self_cancel(order):
        await callback_query.answer("This order can no longer be cancelled.", show_alert=True)
        return

    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Yes, cancel", callback_data=f"tcy_{order_id}")],
        [InlineKeyboardButton(text="Keep order", callback_data="tcn")],
    ])
    await callback_query.message.answer(
        f"Cancel pending order #{order_id[:8]}?", reply_markup=keyboard
    )
    await callback_query.answer()


@dp.callback_query(F.data == "tcn")
async def abort_telegram_order_cancellation(callback_query: types.CallbackQuery):
    await callback_query.message.edit_text("No problem, your order is unchanged.", reply_markup=None)
    await callback_query.answer()


@dp.callback_query(F.data.startswith("tcy_"))
async def confirm_telegram_order_cancellation(callback_query: types.CallbackQuery, bot: Bot):
    order_id = callback_query.data[len("tcy_"):]
    user_id = callback_query.from_user.id
    owned = supabase.table("orders").select(
        "id, restaurant_id, telegram_user_id"
    ).eq("id", order_id).limit(1).execute()
    if not await authorize_callback(
        callback_query, owned.data[0] if owned.data else {}, "customer"
    ):
        return
    outcome = await cancel_pending_order(bot, order_id, telegram_user_id=user_id)
    messages = {
        "cancelled": f"Your order #{order_id[:8]} has been cancelled.",
        "not_found": "We couldn't find that order. Please contact the restaurant.",
        "not_allowed": "This order can't be cancelled. Please contact the restaurant.",
        "already_started": "The kitchen has already started this order. Please contact the restaurant.",
    }
    await callback_query.message.edit_text(
        messages[outcome["result"]], reply_markup=None
    )
    await callback_query.answer(
        "Order cancelled." if outcome["result"] == "cancelled" else "Cancellation checked."
    )


@dp.callback_query(F.data.startswith("reorder_"))
async def handle_reorder(callback_query: types.CallbackQuery, state: FSMContext):
    """Reorder items from a past order"""
    order_id = callback_query.data.replace("reorder_", "")
    user_id = callback_query.from_user.id

    order = supabase.table("orders")\
        .select("restaurant_id, table_id, order_type, order_items(quantity, unit_price, menu_item_id, menu_items(id, name, price, is_available)), restaurants(name, kitchen_chat_id), restaurant_tables(table_number)")\
        .eq("id", order_id)\
        .eq("telegram_user_id", user_id)\
        .execute()

    if not order.data:
        await callback_query.message.answer("❌ Order not found.")
        await callback_query.answer()
        return

    order_data = order.data[0]
    if not await authorize_callback(callback_query, order_data, "customer"):
        return
    reorder_restaurant_id = order_data["restaurant_id"]

    # Rebuild cart, skip unavailable items
    new_cart = {}
    skipped = []
    for item in order_data["order_items"]:
        menu_item = item.get("menu_items")
        
        if menu_item:
            # Normal path — menu item found
            if menu_item.get("is_available") is False:
                skipped.append(menu_item["name"])
                continue
            menu_item_id = menu_item["id"]
            new_cart[menu_item_id] = {
                "name": menu_item["name"],
                "price": float(menu_item["price"]),
                "qty": item["quantity"]
            }
        else:
            # Fallback — use data stored on the order_item itself
            menu_item_id = item.get("menu_item_id")
            if not menu_item_id:
                continue
            new_cart[menu_item_id] = {
                "name": f"Item ({menu_item_id[:8]})",  # best we can do without the join
                "price": float(item.get("unit_price", 0)),
                "qty": item["quantity"]
            }

    if not new_cart:
        await callback_query.message.answer(
            "⚠️ None of the items from this order are currently available."
        )
        await callback_query.answer()
        return

    # Check current session state
    current_data = await state.get_data()
    active_restaurant = current_data.get("restaurant_id")

    if active_restaurant and active_restaurant == reorder_restaurant_id:
        # ✅ Same restaurant session active — merge into current cart
        existing_cart = current_data.get("cart", {})
        for item_id, item in new_cart.items():
            if item_id in existing_cart:
                existing_cart[item_id]["qty"] += item["qty"]
            else:
                existing_cart[item_id] = item
        await state.update_data(cart=existing_cart)

        cart_text = "✅ Items added to your current cart!\n\n"
        total = 0
        for item in new_cart.values():
            item_total = item["price"] * item["qty"]
            cart_text += f"• {item['qty']}x {tg_escape(item['name'])} — ₦{item_total:,.0f}\n"
            total += item_total
        if skipped:
            cart_text += f"\n⚠️ Unavailable (skipped): {', '.join(tg_escape(name) for name in skipped)}"

        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🛒 View Cart", callback_data="view_cart")],
            [InlineKeyboardButton(text="🏠 Main Menu", callback_data="main_menu")]
        ])
        await callback_query.message.answer(cart_text, reply_markup=keyboard)

    elif active_restaurant and active_restaurant != reorder_restaurant_id:
        # ❌ Different restaurant session active
        await callback_query.message.answer(
            "⚠️ You're currently in a session at a different restaurant.\n"
            "Please /cancel first, then scan the correct QR code to reorder."
        )

    else:
        # 📲 No active session — save cart and prompt QR scan
        await state.update_data(
            pending_reorder_cart=new_cart,
            pending_reorder_restaurant_id=reorder_restaurant_id
        )

        cart_text = "📋 Items saved for reorder:\n\n"
        total = 0
        for item in new_cart.values():
            item_total = item["price"] * item["qty"]
            cart_text += f"• {item['qty']}x {tg_escape(item['name'])} — ₦{item_total:,.0f}\n"
            total += item_total
        cart_text += f"\n💰 Total: ₦{total:,.0f}"
        if skipped:
            cart_text += f"\n⚠️ Unavailable (skipped): {', '.join(tg_escape(name) for name in skipped)}"
        
        order_type = order_data.get("order_type", "dine_in")

        if order_type == "dine_in":
            instruction = (
                    "📲 Please scan your table's QR code to place this reorder.\n"
                    "Your items will be loaded automatically."
            )
        else:
            instruction = (
                    "📲 Please scan the restaurant's QR code, or simply message this bot "
                    "again if you're using a dedicated ordering bot, to place this reorder.\n"
                    "Your items will be loaded automatically."
                )

        cart_text += f"\n\n{instruction}"
        

        await callback_query.message.answer(cart_text)

    await callback_query.answer()


# ==================== SEND REPORTS ===========================

# Manual report commands for managers
@dp.message(Command("daily_report"))
async def manual_daily_report(message: types.Message):
    """Manually request daily report (managers only)"""
    # Get restaurant by manager_telegram_id
    restaurant = supabase.table("restaurants")\
        .select("id, name")\
        .eq("manager_telegram_id", message.from_user.id)\
        .execute()
    
    if not restaurant.data:
        await message.answer("⚠️ You are not registered as a restaurant manager.")
        return
    
    await message.answer("📊 Generating daily report...")
    report = await generate_daily_report(supabase, restaurant.data[0]["id"])
    await message.answer(report, parse_mode="Markdown")


@dp.message(Command("weekly_report"))
async def manual_weekly_report(message: types.Message):
    """Manually request weekly report (managers only)"""
    restaurant = supabase.table("restaurants")\
        .select("id, name")\
        .eq("manager_telegram_id", message.from_user.id)\
        .execute()
    
    if not restaurant.data:
        await message.answer("⚠️ You are not registered as a restaurant manager.")
        return
    
    await message.answer("📊 Generating weekly report...")
    report = await generate_weekly_report(supabase, restaurant.data[0]["id"])
    await message.answer(report, parse_mode="Markdown")


# Optional: Monthly report
@dp.message(Command("monthly_report"))
async def manual_monthly_report(message: types.Message):
    """Manually request monthly report (managers only)"""
    restaurant = supabase.table("restaurants")\
        .select("id, name")\
        .eq("manager_telegram_id", message.from_user.id)\
        .execute()
    
    if not restaurant.data:
        await message.answer("⚠️ You are not registered as a restaurant manager.")
        return
    
    await message.answer("📊 Generating monthly report...")
    
    # Get last 30 days
    from datetime import datetime, timedelta
    end_date = datetime.now()
    start_date = end_date - timedelta(days=30)
    
    # You can create a similar function in reports.py
    # For now, let's use weekly report logic
    report = await generate_weekly_report(supabase, restaurant.data[0]["id"], end_date)
    report = report.replace("Weekly Report", "Monthly Report (Last 30 Days)")
    
    await message.answer(report, parse_mode="Markdown")

@dp.message(Command("register_manager"))
async def register_manager(message: types.Message):
    """Register as a restaurant manager"""
    
    # Check if user is already registered
    existing = supabase.table("restaurants")\
        .select("id, name")\
        .eq("manager_telegram_id", message.from_user.id)\
        .execute()
    
    if existing.data:
        await message.answer(
            f"✅ You are already registered as manager of:\n"
            f"• {existing.data[0]['name']}\n\n"
            f"Available commands:\n"
            f"/daily_report - Get today's sales report\n"
            f"/weekly_report - Get this week's report\n"
            f"/monthly_report - Get last 30 days report"
        )
        # Menu refresh is cosmetic and must not delay the reply.
        from command_menus import refresh_menus_for_restaurant

        asyncio.create_task(refresh_menus_for_restaurant(existing.data[0]["id"]))
        return
    
    await message.answer(
        "⚠️ You are not registered as a manager.\n\n"
        "To register, please ask your system administrator to update your restaurant record with your Telegram ID:\n"
        f"Your Telegram ID: `{message.from_user.id}`\n"
        f"Your Username: @{message.from_user.username or 'Not set'}",
        parse_mode="Markdown"
    )


# Admin command to set manager (optional)
@dp.message(Command("set_manager"))
async def set_manager(message: types.Message):
    """Set manager for a restaurant (admin only)"""
    
    # You can add admin check here
    # For now, anyone can use it (you should restrict this)
    # Add this check — only you can run this
    admin_telegram_id = int(ADMIN_TELEGRAM_ID)
    if message.from_user.id != admin_telegram_id:
        return  # silently ignore
    
    args = message.text.split()
    if len(args) < 3:
        await message.answer(
            "Usage: /set_manager [restaurant_id] [telegram_id]\n\n"
            "Example: /set_manager abc123 987654321"
        )
        return
    
    restaurant_id = args[1]
    manager_telegram_id = args[2]
    
    try:
        # Update restaurant
        result = supabase.table("restaurants")\
            .update({
                "manager_telegram_id": int(manager_telegram_id),
                "manager_name": f"Manager {manager_telegram_id}"
            })\
            .eq("id", restaurant_id)\
            .execute()
        
        if result.data:
            await message.answer(
                f"✅ Manager set successfully!\n"
                f"Restaurant: {tg_escape(result.data[0]['name'])}\n"
                f"Manager Telegram ID: {manager_telegram_id}"
            )
            # Refresh only the restaurant whose manager scope just changed.
            from command_menus import refresh_menus_for_restaurant

            asyncio.create_task(refresh_menus_for_restaurant(restaurant_id))
        else:
            await message.answer("❌ Restaurant not found.")
            
    except Exception as e:
        await message.answer(f"❌ Error: {e}")

# ========== KITCHEN MENU MANAGEMENT ==========

def short_id(uuid_str):
    """Shorten UUID to 12 chars by removing dashes"""
    return uuid_str.replace('-', '')[:12]


@dp.message(Command("restock"))
async def kitchen_restock_management(message: types.Message, state: FSMContext):
    restaurant = await get_restaurant_by_kitchen_chat(message.chat.id)
    if not restaurant:
        await message.answer("⚠️ This command only works in a registered kitchen group.")
        return

    items = await get_tracked_inventory_items(restaurant["id"])
    if not items:
        await message.answer("No inventory-tracked menu items found. Enable tracking from the database first.")
        return

    keyboard = InlineKeyboardBuilder()
    for item in items:
        count = int(item.get("inventory_count") or 0)
        keyboard.add(InlineKeyboardButton(
            text=f"{item['name']} ({count})",
            callback_data=f"rsi_{short_id(item['id'])}"
        ))
    keyboard.adjust(1)

    summary = "\n".join(format_inventory_line(item) for item in items)
    await state.clear()
    await message.answer(
        f"📦 <b>{tg_escape(restaurant['name'])} — Restock</b>\n\n"
        f"{summary}\n\n"
        f"Select an item to add stock:",
        reply_markup=keyboard.as_markup()
    )


@dp.callback_query(F.data.startswith("rsi_"))
async def kitchen_select_restock_item(callback_query: types.CallbackQuery, state: FSMContext):
    short_item = callback_query.data.replace("rsi_", "")
    restaurant = await get_restaurant_by_kitchen_chat(callback_query.message.chat.id)
    if not restaurant:
        await callback_query.answer("Kitchen group not recognized.", show_alert=True)
        return

    items = supabase.table("menu_items")\
        .select("id, name, inventory_count, restaurant_id")\
        .eq("restaurant_id", restaurant["id"])\
        .eq("track_inventory", True)\
        .execute()

    item_data = None
    for item in items.data or []:
        if item["id"].replace('-', '')[:12] == short_item:
            item_data = item
            break

    if not item_data:
        await callback_query.answer("Item not found.", show_alert=True)
        return

    await state.update_data(restock_item_id=item_data["id"], restock_item_name=item_data["name"])
    await state.set_state(OrderStates.waiting_for_restock_quantity)
    await callback_query.message.answer(
        f"How many portions of {tg_escape(item_data['name'])} should be added?\n"
        f"Current stock: {int(item_data.get('inventory_count') or 0)}"
    )
    await callback_query.answer()


@dp.message(OrderStates.waiting_for_restock_quantity)
async def handle_restock_quantity(message: types.Message, state: FSMContext):
    if not message.text or not message.text.isdigit():
        await message.answer("⚠️ Please enter a whole number greater than zero.")
        return

    quantity = int(message.text)
    if quantity <= 0:
        await message.answer("⚠️ Restock quantity must be greater than zero.")
        return

    data = await state.get_data()
    item_id = data.get("restock_item_id")
    item_name = data.get("restock_item_name", "Item")

    item = supabase.table("menu_items")\
        .select("inventory_count")\
        .eq("id", item_id)\
        .execute()

    if not item.data:
        await message.answer("Item not found.")
        await state.clear()
        return

    new_count = int(item.data[0].get("inventory_count") or 0) + quantity
    supabase.table("menu_items")\
        .update({"inventory_count": new_count, "is_available": new_count > 0})\
        .eq("id", item_id)\
        .execute()

    try:
        from whatsapp import sync_catalog_item_availability
        await sync_catalog_item_availability(item_id, new_count > 0, supabase)
    except Exception:
        logging.exception("Catalog sync after restock failed for menu_item_id=%s", item_id)

    await state.clear()
    await message.answer(
        f"✅ {tg_escape(item_name)} restocked.\n"
        f"Added: {quantity}\n"
        f"Current stock: {new_count}"
    )


@dp.message(Command("menu"))
async def kitchen_menu_management(message: types.Message):
    chat_id = message.chat.id

    restaurant = supabase.table("restaurants")\
        .select("id, name")\
        .eq("kitchen_chat_id", chat_id)\
        .execute()

    if not restaurant.data:
        await message.answer("⚠️ This command only works in a registered kitchen group.")
        return

    restaurant_id = restaurant.data[0]["id"]
    restaurant_name = restaurant.data[0]["name"]

    categories = await get_categories(restaurant_id)

    if not categories:
        await message.answer("No menu categories found.")
        return

    keyboard = InlineKeyboardBuilder()
    for cat in categories:
        keyboard.add(InlineKeyboardButton(
            text=cat["name"],
            callback_data=f"kmc_{short_id(cat['id'])}"  # kmc_ + 12 = 16 chars
        ))
    keyboard.adjust(2)

    await message.answer(
        f"🍽️ <b>{tg_escape(restaurant_name)} — Menu Management</b>\n\n"
        f"Select a category to manage items:",
        reply_markup=keyboard.as_markup()
    )


async def get_full_id(table: str, short: str, id_field: str = "id"):
    """Resolve a short ID back to full UUID"""
    rows = supabase.table(table).select(id_field).execute()
    for row in rows.data:
        if row[id_field].replace('-', '')[:12] == short:
            return row[id_field]
    return None


@dp.callback_query(F.data.startswith("kmc_"))
async def kitchen_show_category_items(callback_query: types.CallbackQuery):
    short_cat = callback_query.data.replace("kmc_", "")

    # Resolve short category id
    cats = supabase.table("menu_categories").select("id, name, restaurant_id").execute()
    category_data = None
    for c in cats.data:
        if c["id"].replace('-', '')[:12] == short_cat:
            category_data = c
            break

    if not category_data:
        await callback_query.answer("Category not found.")
        return

    category_id = category_data["id"]
    category_name = category_data["name"]
    restaurant_id = category_data["restaurant_id"]

    items = supabase.table("menu_items")\
        .select("id, name, price, is_available, item_type")\
        .eq("category_id", category_id)\
        .order("name")\
        .execute()

    if not items.data:
        await callback_query.message.answer("No items in this category.")
        await callback_query.answer()
        return

    keyboard = InlineKeyboardBuilder()
    for item in items.data:
        status = "✅" if item["is_available"] else "❌"
        # kmt_ + 12 + _ + 12 = 29 chars
        keyboard.add(InlineKeyboardButton(
            text=f"{status} {item['name']} — ₦{float(item['price']):,.0f}",
            callback_data=f"kmt_{short_id(item['id'])}_{short_id(category_id)}"
        ))
    keyboard.adjust(1)
    # kmb_ + 12 = 16 chars
    keyboard.row(InlineKeyboardButton(
        text="🔙 Back to Categories",
        callback_data=f"kmb_{short_id(restaurant_id)}"
    ))

    await callback_query.message.answer(
        f"📋 <b>{tg_escape(category_name)}</b>\n\n"
        f"✅ = Available | ❌ = Unavailable\n"
        f"Tap an item to toggle:",
        reply_markup=keyboard.as_markup()
    )
    await callback_query.answer()


@dp.callback_query(F.data.startswith("kmt_"))
async def kitchen_toggle_item(callback_query: types.CallbackQuery):
    parts = callback_query.data.split("_")
    short_item = parts[1]
    short_cat = parts[2]

    # Resolve item
    all_items = supabase.table("menu_items")\
        .select("id, name, is_available, category_id")\
        .execute()

    item_data = None
    for i in all_items.data:
        if i["id"].replace('-', '')[:12] == short_item:
            item_data = i
            break

    if not item_data:
        await callback_query.answer("Item not found.")
        return

    category_id = item_data["category_id"]
    new_status = not item_data["is_available"]

    supabase.table("menu_items")\
        .update({"is_available": new_status})\
        .eq("id", item_data["id"])\
        .execute()

    # Best-effort: keep the WhatsApp catalog in sync so unavailable items stop
    # showing there too. Never let a sync failure block the kitchen toggle itself.
    try:
        from whatsapp import sync_catalog_item_availability
        await sync_catalog_item_availability(item_data["id"], new_status, supabase)
    except Exception:
        logging.exception("Catalog availability sync failed for menu_item_id=%s", item_data["id"])

    status_text = "✅ Available" if new_status else "❌ Unavailable"
    await callback_query.answer(f"{tg_escape(item_data['name'])} → {status_text}", show_alert=True)

    # Refresh keyboard
    items = supabase.table("menu_items")\
        .select("id, name, price, is_available")\
        .eq("category_id", category_id)\
        .order("name")\
        .execute()

    category = supabase.table("menu_categories")\
        .select("restaurant_id")\
        .eq("id", category_id)\
        .execute()
    restaurant_id = category.data[0]["restaurant_id"]

    keyboard = InlineKeyboardBuilder()
    for item in items.data:
        status = "✅" if item["is_available"] else "❌"
        keyboard.add(InlineKeyboardButton(
            text=f"{status} {item['name']} — ₦{float(item['price']):,.0f}",
            callback_data=f"kmt_{short_id(item['id'])}_{short_id(category_id)}"
        ))
    keyboard.adjust(1)
    keyboard.row(InlineKeyboardButton(
        text="🔙 Back to Categories",
        callback_data=f"kmb_{short_id(restaurant_id)}"
    ))

    await callback_query.message.edit_reply_markup(
        reply_markup=keyboard.as_markup()
    )


async def show_composite_item_admin(callback: CallbackQuery, menu_item_id: str, short_cat:str):
    groups = (
        supabase.table("modifier_groups")
        .select("*, modifier_options(*)")
        .eq("menu_item_id", menu_item_id)
        .order("display_order")
        .execute()
        .data
    )

    kb = InlineKeyboardMarkup(inline_keyboard=[])
    for group in groups:
        kb.inline_keyboard.append(
            [InlineKeyboardButton(text=f"— {group['name']} —", callback_data="noop")]
        )
        for opt in sorted(group["modifier_options"], key=lambda o: o["display_order"]):
            status = "✅" if opt["is_available"] else "🚫"
            kb.inline_keyboard.append([
                InlineKeyboardButton(
                    text=f"{status} {opt['name']}",
                    callback_data=f"toggle_mod_opt:{opt['id']}:{menu_item_id}:{short_cat}",
                )
            ])

    #kb.inline_keyboard.append([
    #    InlineKeyboardButton(text="⬅ Back to menu", callback_data="kitchen_menu_back")
    #])

    kb.inline_keyboard.append([
    InlineKeyboardButton(text="⬅ Back to menu", callback_data=f"kmc_{short_cat}")
    ])
    
    await callback.message.edit_text(
        "Tap any soup or protein to mark it in / out of stock.\n"
        "The swallow itself stays orderable regardless.",
        reply_markup=kb,
    )

@dp.callback_query(F.data.startswith("kmadm_"))
async def kitchen_open_composite_admin(callback_query: CallbackQuery, state: FSMContext):
    parts = callback_query.data.split("_")
    short_item, short_cat = parts[1], parts[2]

    full_id = await get_full_id("menu_items", short_item)
    if not full_id:
        await callback_query.answer("Item not found.")
        return

    await state.update_data(admin_category_short=short_cat)  # needed for the back button below
    await show_composite_item_admin(callback_query, full_id, short_cat)
    await callback_query.answer()

    
@dp.callback_query(F.data.startswith("toggle_mod_opt:"))
async def on_toggle_modifier_option(callback: CallbackQuery):
    _, option_id, menu_item_id, short_cat = callback.data.split(":")

    current = (
        supabase.table("modifier_options")
        .select("is_available, name")
        .eq("id", option_id)
        .single()
        .execute()
        .data
    )
    new_status = not current["is_available"]

    supabase.table("modifier_options").update({"is_available": new_status}).eq("id", option_id).execute()

    await callback.answer(
        f"{tg_escape(current['name'])} marked {'available' if new_status else 'out of stock'}"
    )
    # Refresh the admin view so the ✅/🚫 icon updates in place
    await show_composite_item_admin(callback, menu_item_id, short_cat)


@dp.callback_query(F.data.startswith("kmb_"))
async def kitchen_back_to_categories(callback_query: types.CallbackQuery):
    short_rest = callback_query.data.replace("kmb_", "")

    # Resolve restaurant
    restaurants = supabase.table("restaurants").select("id, name").execute()
    restaurant_data = None
    for r in restaurants.data:
        if r["id"].replace('-', '')[:12] == short_rest:
            restaurant_data = r
            break

    if not restaurant_data:
        await callback_query.answer("Restaurant not found.")
        return

    restaurant_id = restaurant_data["id"]
    categories = await get_categories(restaurant_id)

    keyboard = InlineKeyboardBuilder()
    for cat in categories:
        keyboard.add(InlineKeyboardButton(
            text=cat["name"],
            callback_data=f"kmc_{short_id(cat['id'])}"
        ))
    keyboard.adjust(2)

    await callback_query.message.answer(
        f"🍽️ <b>{tg_escape(restaurant_data['name'])} — Menu Management</b>\n\n"
        f"Select a category to manage items:",
        reply_markup=keyboard.as_markup()
    )
    await callback_query.answer()

# Activate Restaurant subscription
# Admin-only command to activate restaurant subscription (for testing)
@dp.message(Command("activate"))
async def activate_restaurant(message: types.Message):
    # Add this check — only you can run this
    admin_telegram_id = int(ADMIN_TELEGRAM_ID)
    if message.from_user.id != admin_telegram_id:
        return  # silently ignore
    args = message.text.split()
    if len(args) < 3:
        await message.answer("Usage: /activate [restaurant_id] [days]")
        return
    restaurant_id = args[1]
    days = int(args[2]) if args[2].isdigit() else 30
    await upgrade_restaurant(restaurant_id, days=days)
    await message.answer(f"✅ Restaurant activated for {days} days.")


@dp.message(Command("set_pod"))
async def set_pay_on_delivery(message: types.Message):
    admin_telegram_id = int(ADMIN_TELEGRAM_ID)
    if message.from_user.id != admin_telegram_id:
        return
    args = (message.text or "").split()
    if len(args) != 3 or args[2].lower() not in {"on", "off"}:
        await message.answer("Usage: /set_pod <restaurant_id> on|off")
        return

    restaurant_id = args[1]
    enabled = args[2].lower() == "on"
    result = supabase.table("restaurants").update({
        "pay_on_delivery_enabled": enabled,
    }).eq("id", restaurant_id).select("id, name").execute()
    if not result.data:
        await message.answer("Restaurant not found.")
        return
    await message.answer(
        f"✅ Pay on delivery {'enabled' if enabled else 'disabled'} for "
        f"{tg_escape(str(result.data[0].get('name') or restaurant_id))}."
    )


@dp.message(Command("set_branding"))
async def set_restaurant_branding(message: types.Message):
    admin_telegram_id = int(ADMIN_TELEGRAM_ID)
    if message.from_user.id != admin_telegram_id:
        return
    args = (message.text or "").split()
    if len(args) not in (3, 4):
        await message.answer("Usage: /set_branding <restaurant_id> <#hex> [https-logo-url|none]")
        return

    restaurant_id, brand_color = args[1], args[2]
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", brand_color):
        await message.answer("Brand color must be a six-digit hex value, such as #1F2937.")
        return
    updates = {"brand_color": brand_color}
    if len(args) == 4:
        logo_value = args[3]
        if logo_value.lower() == "none":
            updates["logo_url"] = None
        elif logo_value.startswith("https://") and len(logo_value) < 500:
            updates["logo_url"] = logo_value
        else:
            await message.answer("Logo must be an HTTPS URL under 500 characters, or none.")
            return

    result = supabase.table("restaurants").update(updates).eq(
        "id", restaurant_id
    ).select("name, brand_color, logo_url").execute()
    if not result.data:
        await message.answer("Restaurant not found.")
        return
    saved = result.data[0]
    saved_logo = saved.get("logo_url") or "none"
    await message.answer(
        f"✅ Branding saved for {tg_escape(str(saved.get('name') or restaurant_id))}.\n"
        f"Color: {tg_escape(str(saved.get('brand_color') or ''))}\n"
        f"Logo: {tg_escape(str(saved_logo))}"
    )


@dp.message(Command("set_whatsapp_addon"))
async def set_whatsapp_addon(message: types.Message):
    admin_telegram_id = int(ADMIN_TELEGRAM_ID)
    if message.from_user.id != admin_telegram_id:
        return  # silently ignore

    args = message.text.split()
    if len(args) not in (3, 4) or args[2].lower() not in {"on", "off"}:
        await message.answer("Usage: /set_whatsapp_addon <restaurant_id> on|off [days]")
        return

    restaurant_id = args[1]
    enabled = args[2].lower() == "on"
    if enabled:
        if len(args) == 4 and not args[3].isdigit():
            await message.answer("Days must be a positive whole number.")
            return
        days = int(args[3]) if len(args) == 4 else 30
        if days <= 0:
            await message.answer("Days must be a positive whole number.")
            return
        expires_at = (datetime.now(pytz.utc) + timedelta(days=days)).isoformat()
    else:
        if len(args) == 4:
            await message.answer("Usage: /set_whatsapp_addon <restaurant_id> on|off [days]")
            return
        days = None
        expires_at = None

    restaurant = supabase.table("restaurants").select("id, name").eq(
        "id", restaurant_id
    ).execute()
    if not restaurant.data:
        await message.answer("Restaurant not found.")
        return

    supabase.table("restaurants").update({
        "whatsapp_addon_enabled": enabled,
        "whatsapp_addon_expires_at": expires_at,
    }).eq("id", restaurant_id).execute()

    if enabled:
        await message.answer(
            f"✅ WhatsApp add-on enabled for {tg_escape(str(restaurant.data[0].get('name') or restaurant_id))} for {days} days."
        )
    else:
        await message.answer(
            f"✅ WhatsApp add-on disabled for {tg_escape(str(restaurant.data[0].get('name') or restaurant_id))}."
        )

# ========== TEST COMMANDS =============
#Remove before deploying to production
#@dp.message(Command("test_sub"))
#async def test_subscription(message: types.Message):
#    """Temporary test command - remove in production"""
#    restaurant = supabase.table("restaurants")\
#        .select("id, name, subscription_status, subscription_expires_at")\
#        .limit(1)\
#        .execute()
#    
#    if not restaurant.data:
#        await message.answer("No restaurants found.")
#        return
#    
#    r = restaurant.data[0]
#    is_active = await is_subscription_active(r["id"])
#    
#    await message.answer(
#        f"🧪 Test Result:\n\n"
#        f"Restaurant: {r['name']}\n"
#        f"Status: {r['subscription_status']}\n"
#        f"Expires: {r['subscription_expires_at']}\n"
#       f"is_active check: {'✅ Active' if is_active else '❌ Inactive'}"
#    )

#async def expire_subscriptions():
#    try:
#        supabase.table("restaurants")\
#            .update({"subscription_status": "expired"})\
#            .in_("subscription_status", ["trialing", "active"])\
#            .lt("subscription_expires_at", datetime.now(pytz.utc).isoformat())\
#            .execute()
#        #logger.info("✅ Subscription expiry check complete")
#    except Exception as e:
#        #logger.error(f"Error expiring subscriptions: {e}")
#        print (e)
##
#
#@dp.message(Command("test_expire"))
#async def test_expire(message: types.Message):
#    """Manually trigger expiry check - remove in production"""
#    await expire_subscriptions()
#    await message.answer("✅ Expiry check ran. Check your restaurants table.")



## For production with FastAPI/webhook
## Don't use polling
#async def main():
#    logging.basicConfig(
#        level=logging.INFO,
#        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
#    )
#    
#    # Schedule reports
#    # Daily report at 11:59 PM (sent to managers)
#    scheduler.add_job(
#        send_daily_reports,
#        CronTrigger(hour=23, minute=59, timezone=pytz.timezone('Africa/Lagos')),
#        id='daily_reports'
#    )
#    
#   # Weekly report every Monday at 9:00 AM (sent to managers)
#    scheduler.add_job(
#        send_weekly_reports,
 #       CronTrigger(day_of_week='mon', hour=9, minute=0, timezone=pytz.timezone('Africa/Lagos')),
 #       id='weekly_reports'
 #   )
 #   
#    # Start scheduler
#    scheduler.start()
#    logging.info("✅ Scheduler started")
#    logging.info("📊 Daily reports: Every day at 11:59 PM → Managers")
#    logging.info("📊 Weekly reports: Every Monday at 9:00 AM → Managers")
#    
#    # Delete webhook if exists
#    await bot.delete_webhook(drop_pending_updates=True)
#    
#    logging.info("🤖 Starting bot...")
#    
#   # Start polling
 #   await dp.start_polling(bot)
#
#if __name__ == "__main__":
 #   asyncio.run(main())


 # ============== Added Improvements ==============
# - Reorder from history with availability check
@dp.message(Command("status"))
async def order_status(message: types.Message, state: FSMContext):
    user_id = message.from_user.id
    
    order = supabase.table("orders")\
        .select("id, restaurant_id, order_status, order_type, dispatch_sent_at, payment_status, payment_method, total_amount, created_at")\
        .eq("telegram_user_id", user_id)\
        .eq("order_channel", "telegram")\
        .order("created_at", desc=True)\
        .limit(1)\
        .execute()
    
    if not order.data:
        await message.answer("No active orders found.")
        return
    
    o = order.data[0]
    emoji = {"pending": "⏳", "received": "⏳", "preparing": "🍳", "ready": "📦", "delivered": "✅", "cancelled": "❌"}.get(o["order_status"], "📦")
    keyboard = None
    if can_self_cancel(o):
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="❌ Cancel order", callback_data=f"tcx_{o['id']}")
        ]])
    total_text = bold_amount(f"₦{float(o['total_amount']):,.0f}", 'telegram')
    await message.answer(
        f"{emoji} <b>Active Order</b>\n\n"
        f"Order: #{o['id'][:8]}\n"
        f"Status: {build_order_status_text(o, None, 'telegram')}\n"
        f"Payment: {tg_escape(o['payment_status'].capitalize())}\n"
        f"Total: {total_text}",
        reply_markup=keyboard,
        parse_mode="HTML",
    )


# kitchen counter for pending orders
@dp.message(Command("pending"))
async def pending_orders(message: types.Message):
    chat_id = message.chat.id
    
    restaurant = supabase.table("restaurants")\
        .select("id, name")\
        .eq("kitchen_chat_id", chat_id)\
        .execute()
    
    if not restaurant.data:
        return
    
    pending = supabase.table("orders")\
        .select("id, payment_method, payment_status")\
        .eq("restaurant_id", restaurant.data[0]["id"])\
        .eq("order_status", "pending")\
        .execute()
    
    preparing = supabase.table("orders")\
        .select("id", count="exact")\
        .eq("restaurant_id", restaurant.data[0]["id"])\
        .eq("order_status", "preparing")\
        .execute()
    
    await message.answer(
        f"📊 <b>Current Queue</b>\n\n"
        f"⏳ Pending: {len(filter_orders_visible_to_kitchen(pending.data or []))}\n"
        f"🍳 Preparing: {preparing.count or 0}\n\n"
        f"Tip: /order &lt;id&gt; re-posts an order ticket."
    )


@dp.message(Command("order"))
async def kitchen_order_lookup(message: types.Message, bot: Bot):
    """Re-post a kitchen ticket by short id, scoped to this chat's restaurant."""
    parts = (message.text or "").split(maxsplit=1)
    token = normalize_order_reference(parts[1] if len(parts) > 1 else "")
    if not token:
        await message.answer("Usage: /order <id> (for example /order 9A15)")
        return

    user_id = message.from_user.id if message.from_user else None
    restaurant = resolve_staff_restaurant(message.chat.id, user_id)
    if not restaurant:
        await message.answer(
            "⚠️ /order only works in a registered kitchen group or from the restaurant manager."
        )
        return

    matches = find_orders_by_short_id(restaurant["id"], token)
    if not matches:
        await message.answer(
            f"No order #{token} found for this restaurant."
        )
        return

    if len(matches) > 1:
        rows = [
            [InlineKeyboardButton(
                text=f"#{order_short_id(order['id'])} — {order.get('order_status', 'unknown')}",
                callback_data=f"orderpick_{order['id']}",
            )]
            for order in matches[:5]
        ]
        await message.answer(
            f"Multiple orders match #{token}. Choose one:",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )
        return

    order = fetch_kitchen_order(matches[0]["id"], restaurant["id"])
    if not order or not filter_orders_visible_to_kitchen([order]):
        await message.answer(f"Order #{token} is not available to the kitchen yet.")
        return

    sent = await send_fresh_kitchen_ticket(
        bot, order,
        chat_id=restaurant.get("kitchen_chat_id") or message.chat.id,
        heading="🎫 <b>ORDER",
    )
    if sent:
        await message.answer(f"🎫 Ticket for #{token} posted.")
    else:
        await message.answer(f"Could not post the ticket for #{token}.")


@dp.callback_query(F.data.startswith("orderpick_"))
async def kitchen_order_pick(callback_query: types.CallbackQuery, bot: Bot):
    """Post the ticket chosen from an ambiguous /order result."""
    order_id = callback_query.data[len("orderpick_"):]
    order = fetch_kitchen_order(order_id)
    if not order or not filter_orders_visible_to_kitchen([order]):
        await answer_callback_quietly(callback_query, "Order not found.", show_alert=True)
        return
    if not await authorize_callback(callback_query, order, "kitchen"):
        return
    await answer_callback_quietly(callback_query)

    sent = await send_fresh_kitchen_ticket(
        bot, order,
        chat_id=(order.get("restaurants") or {}).get("kitchen_chat_id") or callback_query.message.chat.id,
        heading="🎫 <b>ORDER",
    )
    await answer_callback_quietly(
        callback_query,
        "Ticket posted." if sent else "Could not post the ticket.",
        show_alert=True,
    )


@dp.message(Command("board"))
async def manual_order_board_refresh(message: types.Message, bot: Bot):
    chat_id = message.chat.id

    restaurant = supabase.table("restaurants")\
        .select("id, name")\
        .eq("kitchen_chat_id", chat_id)\
        .execute()

    if not restaurant.data:
        await message.answer("⚠️ This command only works in a registered kitchen group.")
        return

    await refresh_kitchen_order_board(bot, restaurant.data[0]["id"])
    await message.answer("📋 Live order board refreshed.")


# Command to start a delivery session from any text message (for delivery-only bots)
@dp.message(StateFilter(None), F.text)
async def generic_text_entry(message: types.Message, state: FSMContext, bot: Bot, delivery_restaurant_id: str | None = None):
    """Delivery-only bots: any text with no active session starts ordering.
    No-ops for the main QR bot, since delivery_restaurant_id is None there."""
    if delivery_restaurant_id:
        await start_delivery_session(message, state, bot, delivery_restaurant_id)
