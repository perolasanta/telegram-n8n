from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, JSONResponse
from aiogram.types import Update
from bot import (
    bot,
    dp,
    supabase,
    ADMIN_TELEGRAM_ID,
    delivery_bots,
    load_delivery_bots,
    create_paystack_subaccount,
    send_order_to_kitchen_from_db,
    deduct_inventory_for_order,
    send_restock_alert,
    notify_order_customer,
    send_order_receipt,
    is_staff,
    tg_escape,
    is_subscription_active,
    cancel_pending_order,
    check_recent_migration_columns,
    refresh_kitchen_order_board,
)
from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.client.default import DefaultBotProperties
import os
import json
import logging
import asyncio
import hmac
import hashlib
import html
import re
import time
from urllib.parse import quote

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
import pytz
from datetime import datetime, timedelta
from decimal import Decimal
from reports import generate_daily_report_for_window, generate_weekly_report, get_daily_report_window
from whatsapp import handle_whatsapp_webhook, is_whatsapp_addon_active, make_table_token, resync_catalog_availability
from paystack_transfer import build_order_status_text, paystack_fee, transfer_customer_wording
from command_menus import apply_command_menus

import httpx
import http_clients


FASTAPI_WEBHOOK_URL = os.getenv("FASTAPI_WEBHOOK_URL","https://telegram-n8n-restaurant-bot.onrender.com")  # Replace with your actual webhook URL
PAYSTACK_SECRET_KEY = os.getenv("PAYSTACK_SECRET_KEY")
TELEGRAM_BOT_USERNAME = os.getenv("TELEGRAM_BOT_USERNAME")

# Optional webhook hardening. Both are unset by default so existing deployments
# keep working exactly as before until the owner adds the values.
WHATSAPP_APP_SECRET = os.getenv("WHATSAPP_APP_SECRET")
TELEGRAM_WEBHOOK_SECRET = os.getenv("TELEGRAM_WEBHOOK_SECRET")
ADMIN_API_KEY = os.getenv("ADMIN_API_KEY")

# URL of  n8n Heartbeat Webhook
N8N_HEARTBEAT_URL=os.getenv("N8N_HEARTBEAT_URL", "https://n8n-atad.onrender.com/webhook/heartbeat")


app = FastAPI(title="Telegram Bot webservice", version= "1.0.0",
              description="Fastapi webservice to service Telegram bot through webhook")

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Owner-facing fee drift alerts are throttled in memory: one per method per day.
FEE_DRIFT_ALERT_WINDOW_SECONDS = 24 * 60 * 60
_fee_drift_alerted_at: dict[str, float] = {}

scheduler = AsyncIOScheduler(timezone = pytz.timezone("Africa/Lagos"))

# ---------------------------------------------------------------------------
# Webhook and admin-route hardening helpers
# ---------------------------------------------------------------------------

ADMIN_MAX_FAILED_ATTEMPTS = 5
ADMIN_FAILURE_WINDOW_SECONDS = 600
_admin_failed_attempts: dict[str, list[float]] = {}


def _whatsapp_signature_ok(body: bytes, header: str | None) -> bool:
    """Verify Meta's X-Hub-Signature-256 header against the raw request body."""
    if not WHATSAPP_APP_SECRET:
        return True
    if not header or not header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(
        WHATSAPP_APP_SECRET.encode("utf-8"), body, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(header, expected)


def _telegram_secret_ok(request: Request) -> bool:
    """Verify Telegram's secret header when TELEGRAM_WEBHOOK_SECRET is set."""
    if not TELEGRAM_WEBHOOK_SECRET:
        return True
    supplied = request.headers.get("x-telegram-bot-api-secret-token") or ""
    return hmac.compare_digest(supplied, TELEGRAM_WEBHOOK_SECRET)


def _webhook_secret_kwargs() -> dict:
    """Only send secret_token when configured, so unset deployments are unchanged."""
    return {"secret_token": TELEGRAM_WEBHOOK_SECRET} if TELEGRAM_WEBHOOK_SECRET else {}


def _admin_client_key(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _admin_key_matches(request: Request) -> bool:
    if not ADMIN_API_KEY:
        return False
    supplied = request.headers.get("x-admin-key") or ""
    return hmac.compare_digest(supplied, ADMIN_API_KEY)


def _admin_retry_after(key: str) -> int:
    now = time.monotonic()
    attempts = [
        stamp for stamp in _admin_failed_attempts.get(key, [])
        if now - stamp < ADMIN_FAILURE_WINDOW_SECONDS
    ]
    if attempts:
        _admin_failed_attempts[key] = attempts
    else:
        _admin_failed_attempts.pop(key, None)
    if len(attempts) < ADMIN_MAX_FAILED_ATTEMPTS:
        return 0
    return max(1, int(ADMIN_FAILURE_WINDOW_SECONDS - (now - attempts[0])))


def authorize_admin(request: Request):
    """Return None when authorized, otherwise the response to send.

    A correct key is always allowed (and clears earlier failures). Incorrect
    keys are limited to five attempts per client per ten minutes.
    """
    key = _admin_client_key(request)
    if _admin_key_matches(request):
        _admin_failed_attempts.pop(key, None)
        return None
    retry_after = _admin_retry_after(key)
    if retry_after:
        return JSONResponse(
            {"ok": False, "error": "too many attempts"},
            status_code=429,
            headers={"Retry-After": str(retry_after)},
        )
    _admin_failed_attempts.setdefault(key, []).append(time.monotonic())
    return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)


# Applied to every HTML page this service serves. The landing pages keep their
# https:/data: image source so tenant logos still render.
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}

LANDING_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; img-src https: data:; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


def sanitize_brand_color(value):
    value = str(value or "")
    return value if re.fullmatch(r"#[0-9a-fA-F]{6}", value) else "#1F2937"


def readable_text_color(hex_color):
    color = sanitize_brand_color(hex_color).lstrip("#")
    channels = [int(color[index:index + 2], 16) / 255 for index in (0, 2, 4)]
    linear = [channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4 for channel in channels]
    luminance = 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]
    white_contrast = 1.05 / (luminance + 0.05)
    dark_luminance = 0.2126 * (17 / 255 / 12.92) + 0.7152 * (17 / 255 / 12.92) + 0.0722 * (17 / 255 / 12.92)
    dark_contrast = (luminance + 0.05) / (dark_luminance + 0.05)
    return "#FFFFFF" if white_contrast >= dark_contrast else "#111111"


def sanitize_logo_url(value):
    if isinstance(value, str) and value.startswith("https://") and len(value) < 500:
        return value
    return None


def format_display_number(digits):
    digits = re.sub(r"\D", "", str(digits or ""))
    if digits.startswith("0") and len(digits) == 11:
        digits = "234" + digits[1:]
    if digits.startswith("234") and len(digits) == 13:
        return f"+234 {digits[3:6]} {digits[6:9]} {digits[9:]}"
    return f"+{digits}" if digits else ""


def build_landing_links(table_number, public_code, display_number):
    digits = re.sub(r"[^0-9]", "", str(display_number or ""))
    if not 8 <= len(digits) <= 15:
        return None
    is_table = table_number is not None and str(table_number) != "EXTERNAL"
    message = f"Table {table_number} ref:{public_code}" if is_table else f"Hi ref:{public_code}"
    return f"https://wa.me/{quote(digits, safe='')}?text={quote(message, safe='')}"


@app.get("/t/{public_code}", response_class=HTMLResponse)
async def table_landing(public_code: str):
    no_store = LANDING_HEADERS.copy()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", public_code or ""):
        return HTMLResponse("<!doctype html><title>Not found</title><h1>Not found</h1>", status_code=404, headers=no_store)

    result = supabase.table("restaurant_tables").select(
        "id, table_number, restaurant_id, restaurants(name, whatsapp_display_number, whatsapp_phone_number_id, whatsapp_addon_enabled, whatsapp_addon_expires_at, subscription_status, subscription_expires_at, brand_color, logo_url)"
    ).eq("public_code", public_code).eq("is_active", True).limit(1).execute()
    if not result.data:
        return HTMLResponse(
            "<!doctype html><title>QR code not found</title><h1>This QR code isn't valid. Please ask the staff.</h1>",
            status_code=404,
            headers=no_store,
        )

    table = result.data[0]
    restaurant_value = table.get("restaurants") or {}
    restaurant = restaurant_value[0] if isinstance(restaurant_value, list) and restaurant_value else restaurant_value
    if not isinstance(restaurant, dict):
        restaurant = {}
    if not await is_subscription_active(table.get("restaurant_id")):
        return HTMLResponse(
            "<!doctype html><title>Ordering unavailable</title><h1>This restaurant isn't taking orders right now.</h1>",
            headers=no_store,
        )

    if not TELEGRAM_BOT_USERNAME:
        logger.error("TELEGRAM_BOT_USERNAME is missing; cannot build table landing link")
        return HTMLResponse(
            "<!doctype html><title>Temporarily unavailable</title><h1>Ordering is temporarily unavailable.</h1>",
            status_code=503,
            headers=no_store,
        )

    telegram_url = f"https://t.me/{quote(TELEGRAM_BOT_USERNAME, safe='')}?start={quote(public_code, safe='')}"
    display_number = restaurant.get("whatsapp_display_number")
    table_link_secret = os.getenv("TABLE_LINK_SECRET")
    if not table_link_secret:
        logger.error("TABLE_LINK_SECRET is unset; hiding WhatsApp table link for restaurant_id=%s", table.get("restaurant_id"))
    token_ttl_minutes = os.getenv("LANDING_TOKEN_TTL_MINUTES", "15")
    try:
        token_ttl_minutes = int(token_ttl_minutes)
        if token_ttl_minutes <= 0:
            token_ttl_minutes = 15
    except (TypeError, ValueError):
        token_ttl_minutes = 15
    table_token = make_table_token(
        public_code, table_link_secret, datetime.now(pytz.utc), token_ttl_minutes
    ) if table_link_secret else None
    display_number_valid = build_landing_links(
        table.get("table_number"), public_code, display_number
    ) is not None
    whatsapp_url = build_landing_links(
        table.get("table_number"), table_token, display_number
    ) if table_token and display_number_valid else None
    addon_active = is_whatsapp_addon_active(restaurant)
    whatsapp_available = (
        whatsapp_url is not None
        and table_link_secret
        and restaurant.get("whatsapp_phone_number_id")
        and addon_active
    )
    if not whatsapp_available:
        failed_conditions = []
        if not display_number_valid:
            failed_conditions.append("display number invalid")
        if not table_link_secret:
            failed_conditions.append("table link secret missing")
        if not restaurant.get("whatsapp_phone_number_id"):
            failed_conditions.append("phone id missing")
        if not addon_active:
            failed_conditions.append("add-on inactive")
        logger.warning(
            "WhatsApp button hidden for restaurant_id=%s: %s",
            table.get("restaurant_id"), ", ".join(failed_conditions),
        )
        return RedirectResponse(telegram_url, status_code=302, headers=no_store)

    table_number = table.get("table_number")
    is_table = table_number is not None and str(table_number) != "EXTERNAL"
    restaurant_name = str(restaurant.get("name") or "Restaurant")
    title = html.escape(restaurant_name, quote=True)
    brand_color = sanitize_brand_color(restaurant.get("brand_color"))
    brand_text_color = readable_text_color(brand_color)
    logo_url = sanitize_logo_url(restaurant.get("logo_url"))
    logo_html = ""
    if logo_url:
        logo_url_attr = html.escape(quote(logo_url, safe=":/?#[]@!$&'()*+,;=%"), quote=True)
        logo_html = f'<img class="logo" src="{logo_url_attr}" alt="">'
    initials = "".join(part[0] for part in restaurant_name.split()[:2]).upper() or "C"
    initials_html = html.escape(initials, quote=True)
    location_label = f"Table {table_number} · Dine-in" if is_table else "Delivery & pickup"
    phone_label = html.escape(format_display_number(display_number), quote=True)
    table_pill = html.escape(location_label, quote=True)
    page = (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1, viewport-fit=cover\">"
        f"<title>{title}</title><meta property=\"og:title\" content=\"{title}\">"
        "<style>*{box-sizing:border-box}body{font:16px/1.5 system-ui,-apple-system,sans-serif;"
        "margin:0;min-height:100vh;min-height:100dvh;padding:env(safe-area-inset-top) 16px env(safe-area-inset-bottom);"
        "display:flex;justify-content:center;color:#111827;background:#f8fafc}.shell{width:100%;max-width:480px;"
        "margin:auto 0;padding:16px 0}.brand{background:var(--brand);color:var(--brand-text);border-radius:24px;"
        "padding:24px 20px;display:flex;align-items:center;gap:16px}.avatar{width:68px;height:68px;flex:none;"
        "position:relative;border-radius:50%;display:grid;place-items:center;background:rgba(255,255,255,.22);"
        "font-size:22px;font-weight:800}.logo{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;"
        "border-radius:50%}.brand h1{font-size:24px;line-height:1.2;margin:0 0 10px;overflow-wrap:anywhere}"
        ".pill{display:inline-block;border:1px solid currentColor;border-radius:999px;padding:4px 10px;"
        "font-size:13px;font-weight:650}.content{padding:24px 4px}.content h2{font-size:21px;margin:0 0 16px}"
        ".action{min-height:60px;width:100%;padding:15px 18px;border:0;border-radius:16px;display:flex;"
        "align-items:center;justify-content:center;gap:12px;color:#fff;text-decoration:none;font-size:17px;"
        "font-weight:750;margin:0 0 12px}.action svg{width:24px;height:24px;flex:none}.telegram{background:#229ED9}"
        ".whatsapp{background:#25D366}.muted{text-align:center;font-size:13px;color:#64748b;margin:-4px 0 22px}"
        ".steps{border-top:1px solid #e2e8f0;padding-top:20px}.steps h2{font-size:17px;margin:0 0 12px}"
        ".steps ol{list-style:none;padding:0;margin:0;display:grid;grid-template-columns:repeat(3,1fr);gap:8px}"
        ".steps li{font-size:12px;color:#475569;text-align:center}.step{display:grid;place-items:center;width:30px;"
        "height:30px;border-radius:50%;background:#e2e8f0;color:#0f172a;font-weight:800;margin:0 auto 7px}"
        "footer{text-align:center;color:#64748b;font-size:12px;padding:18px 0 4px}@media(prefers-color-scheme:dark){"
        "body{background:#0f172a;color:#f8fafc}.steps{border-color:#334155}.steps li,.muted,footer{color:#94a3b8}"
        ".step{background:#334155;color:#f8fafc}}</style></head><body><main class=\"shell\">"
        f"<header class=\"brand\" style=\"--brand:{brand_color};--brand-text:{brand_text_color}\">"
        f"<span class=\"avatar\" aria-hidden=\"true\">{initials_html}{logo_html}</span>"
        f"<div><h1>{title}</h1><span class=\"pill\">{table_pill}</span></div></header>"
        "<section class=\"content\"><h2>How would you like to order?</h2>"
        f"<a class=\"action telegram\" href=\"{html.escape(telegram_url, quote=True)}\">"
        "<svg viewBox=\"0 0 24 24\" aria-hidden=\"true\"><path fill=\"currentColor\" d=\"M21.8 3.2 18.7 20c-.2 1.2-.9 1.5-1.8.9l-5-3.7-2.4 2.3c-.3.3-.5.5-1 .5l.4-5.1 9.3-8.4c.4-.4-.1-.6-.6-.2L6.1 13.6l-5-1.6c-1.1-.3-1.1-1.1.2-1.6L20.9 2.7c.9-.3 1.6.2.9.5Z\"/></svg>"
        "Continue on Telegram</a>"
        f"<a class=\"action whatsapp\" href=\"{html.escape(whatsapp_url, quote=True)}\">"
        "<svg viewBox=\"0 0 24 24\" aria-hidden=\"true\"><path fill=\"currentColor\" d=\"M12 2a9.8 9.8 0 0 0-8.5 14.7L2 22l5.5-1.4A10 10 0 1 0 12 2Zm0 18a8 8 0 0 1-4.1-1.1l-.3-.2-3.2.8.9-3.1-.2-.3A8 8 0 1 1 12 20Zm4.4-6c-.2-.1-1.5-.8-1.8-.9-.2-.1-.4-.1-.5.1l-.8 1c-.1.2-.3.2-.5.1a6.5 6.5 0 0 1-3.2-2.8c-.2-.3.2-.3.7-1.2.1-.2 0-.3 0-.4l-.8-1.9c-.2-.5-.4-.4-.5-.4h-.5c-.2 0-.4.1-.6.3-.2.2-.8.8-.8 2s.8 2.3.9 2.4a9 9 0 0 0 3.5 3.1c1.3.6 1.8.7 2.4.6.4-.1 1.5-.6 1.7-1.2.2-.6.2-1.1.1-1.2 0-.1-.2-.2-.4-.3Z\"/></svg>"
        "Continue on WhatsApp</a>"
        f"<p class=\"muted\">or message us on {phone_label}</p></section>"
        "<section class=\"steps\"><h2>How it works</h2><ol>"
        "<li><span class=\"step\">1</span>Pick your items</li>"
        "<li><span class=\"step\">2</span>Choose how to pay</li>"
        "<li><span class=\"step\">3</span>We prepare it</li></ol></section>"
        "<footer>Powered by Chowlin</footer></main>"
        "</body></html>"
    )
    return HTMLResponse(page, headers=no_store)

# ADD THESE FUNCTIONS

def _parse_cutoff(raw):
    """Parse a Supabase timestamptz value into a timezone-aware datetime, or None.

    Supabase returns timestamptz columns as ISO strings (e.g.
    ``2026-10-04T20:00:00+00:00``). Returns None when the cursor is NULL or
    the value can't be parsed, which lets the caller treat it as a first run.
    """
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None


def _advance_daily_report_cursor(supabase, restaurant_id: str, end: datetime, old_cutoff) -> bool:
    """Conditionally advance a restaurant's daily-report cursor to ``end``.

    Issues ``UPDATE restaurants SET last_daily_report_cutoff = :end
    WHERE id = :rid AND last_daily_report_cutoff IS NOT DISTINCT FROM :old_cutoff``
    (using ``.is_`` for the NULL case and ``.eq`` otherwise). Returns True if a
    row was updated by this call (this run advanced the cursor), or False if no
    row matched (another run already advanced it) or the update errored.

    The cursor is set to the window end, not to the send time, so no order falls
    in a gap between reports.
    """
    end_iso = end.astimezone(pytz.utc).isoformat()
    query = supabase.table("restaurants")\
        .update({"last_daily_report_cutoff": end_iso})\
        .eq("id", restaurant_id)
    if old_cutoff is None:
        query = query.is_("last_daily_report_cutoff", "null")
    else:
        query = query.eq("last_daily_report_cutoff", old_cutoff.astimezone(pytz.utc).isoformat())
    try:
        result = query.execute()
    except Exception as e:
        logger.error(f"Failed to advance daily report cursor for restaurant_id={restaurant_id}: {e}")
        return False
    return any((row.get("id") == restaurant_id) for row in (result.data or []))


async def send_daily_reports():
    """Cursor-based daily reports: each report covers [previous cutoff, now).

    Per restaurant, reads ``last_daily_report_cutoff``, computes the window with
    ``get_daily_report_window``, builds and sends the report, and only after the
    Telegram send succeeds conditionally advances the cursor to the window end.

    Guarantees:
      * A failed send leaves the cursor untouched, so the next run re-covers the
        missed span (clamped to 48h by get_daily_report_window).
      * The conditional update prevents a concurrent run from double-advancing
        the cursor; if another run already advanced it, this run logs and skips.
      * One restaurant failing never stops the loop for the others.
    """
    now = datetime.now(pytz.utc)  # captured once, at the start of generation
    try:
        restaurants = supabase.table("restaurants")\
            .select("id, name, manager_telegram_id, manager_name, last_daily_report_cutoff")\
            .eq("subscription_status", "active")\
            .not_.is_("manager_telegram_id", "null")\
            .execute()
    except Exception as e:
        logger.error(f"Error fetching restaurants for daily reports: {e}", exc_info=True)
        return

    for restaurant in restaurants.data:
        restaurant_id = restaurant["id"]
        manager_id = restaurant.get("manager_telegram_id")
        if not manager_id:
            continue
        try:
            old_cutoff = _parse_cutoff(restaurant.get("last_daily_report_cutoff"))
            start, end = get_daily_report_window(old_cutoff, now)
            if start is None or end is None:
                logger.info(
                    "Daily report: empty window for restaurant_id=%s, skipping",
                    restaurant_id,
                )
                continue

            report = await generate_daily_report_for_window(supabase, restaurant_id, start, end)

            try:
                await bot.send_message(
                    manager_id,
                    report,
                    parse_mode="Markdown"
                )
            except Exception as e:
                # Leave the cursor unchanged so the next run covers this span.
                logger.error(
                    "Failed to send daily report to manager of %s "
                    "(restaurant_id=%s, window=%s to %s): %s",
                    restaurant.get("name"), restaurant_id,
                    start.isoformat(), end.isoformat(), e,
                )
                continue

            advanced = _advance_daily_report_cursor(supabase, restaurant_id, end, old_cutoff)
            if advanced:
                logger.info(
                    "Daily report sent to manager of %s "
                    "(restaurant_id=%s, window=%s to %s)",
                    restaurant.get("name"), restaurant_id,
                    start.isoformat(), end.isoformat(),
                )
            else:
                # Another run already advanced the cursor; don't advance again.
                logger.warning(
                    "Daily report cursor for restaurant_id=%s was already advanced "
                    "by another run; not advancing again (window=%s to %s)",
                    restaurant_id, start.isoformat(), end.isoformat(),
                )
        except Exception as e:
            # One restaurant failing must not stop the loop for the others.
            logger.error(
                "Error in daily report for restaurant_id=%s: %s",
                restaurant_id, e, exc_info=True,
            )
            continue


async def send_weekly_reports():
    """Send weekly reports to all restaurant managers"""
    try:
        restaurants = supabase.table("restaurants")\
            .select("id, name, manager_telegram_id, manager_name")\
            .eq("subscription_status", "active")\
            .not_.is_("manager_telegram_id", "null")\
            .execute()
        
        for restaurant in restaurants.data:
            manager_id = restaurant.get("manager_telegram_id")
            if not manager_id:
                continue
            
            report = await generate_weekly_report(supabase, restaurant["id"])
            
            try:
                await bot.send_message(
                    manager_id,
                    report,
                    parse_mode="Markdown"
                )
                logger.info(f"Weekly report sent to manager of {restaurant['name']}")
            except Exception as e:
                logger.error(f"Failed to send weekly report: {e}")
                
    except Exception as e:
        logger.error(f"Error in send_weekly_reports: {e}")


async def expire_subscriptions():
    try:
        supabase.table("restaurants")\
            .update({"subscription_status": "expired"})\
            .in_("subscription_status", ["trialing", "active"])\
            .lt("subscription_expires_at", datetime.now(pytz.utc).isoformat())\
            .execute()
        logger.info("✅ Subscription expiry check complete")
    except Exception as e:
        logger.error(f"Error expiring subscriptions: {e}")

async def notify_expiring_subscriptions():
    try:
        warning_date = (datetime.now(pytz.utc) + timedelta(days=3)).isoformat()
        restaurants = supabase.table("restaurants")\
            .select("name, manager_telegram_id, subscription_expires_at")\
            .in_("subscription_status", ["trialing", "active"])\
            .lt("subscription_expires_at", warning_date)\
            .not_.is_("manager_telegram_id", "null")\
            .execute()
        for r in restaurants.data:
            manager_id = r.get("manager_telegram_id")
            if not manager_id:
                continue
            expires_at = datetime.fromisoformat(r["subscription_expires_at"].replace('Z', '+00:00'))
            days_left = (expires_at - datetime.now(pytz.utc)).days
            try:
                await bot.send_message(
                    manager_id,
                    f"⚠️ *Subscription Expiring Soon*\n\n"
                    f"Your subscription for *{r['name']}* expires in *{days_left} day(s)*.\n"
                    f"Please renew to avoid service interruption.",
                    parse_mode="Markdown"
                )
            except Exception as e:
                logger.error(f"Failed to notify manager of {r['name']}: {e}")
    except Exception as e:
        logger.error(f"Error in notify_expiring_subscriptions: {e}")



async def ping_n8n_periodically():
    #Background task to keep n8n awake on Render's free tier.
    while True:
        try:
            client = http_clients.get_n8n_client()
            response = await client.get(N8N_HEARTBEAT_URL, timeout=http_clients.N8N_TIMEOUT)
            print(f"Pinged n8n: {response.status_code}")
        except Exception as e:
            print(f"Ping failed: {e}")

        # Ping every 10 minutes to stay within Render's 15-min window
        await asyncio.sleep(600)


async def get_bot_for_order(order_data: dict) -> Bot:
    """Pick the correct Bot instance to reply with, based on which restaurant/channel the order came from."""
    restaurant_id = order_data.get("restaurant_id")
    if restaurant_id and restaurant_id in delivery_bots:
        return delivery_bots[restaurant_id]
    return bot  # fallback to main bot if no delivery bot is found

@app.post("/webhook")
async def webhook(request:Request):
    if not _telegram_secret_ok(request):
        return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
    try:
        data = await request.json()
        update = Update(**data)
        await dp.feed_update (bot=bot, update=update)
    except Exception as e:
        logger.error(f"Error processing main webhook update: {e}", exc_info=True)

    return {"ok": True}


@app.get("/webhook/whatsapp")
async def whatsapp_verify(request: Request):
    params = request.query_params
    if params.get ("hub.mode") == "subscribe" and params.get("hub.verify_token") == os.getenv("WHATSAPP_VERIFY_TOKEN"):
        return PlainTextResponse(params.get("hub.challenge"))
    return PlainTextResponse("Verification failed", status_code=403)

@app.post("/webhook/whatsapp")
async def whatsapp_webhook(request: Request):
    body = await request.body()
    if not _whatsapp_signature_ok(body, request.headers.get("x-hub-signature-256")):
        return JSONResponse({"status": "forbidden"}, status_code=403)
    payload = json.loads(body) if body else {}
    try:
        await handle_whatsapp_webhook(payload, supabase, bot)  # bot = your existing Telegram bot
    except Exception as e:
        logger.error(f"WhatsApp webhook error: {e}", exc_info=True)
    return {"status": "ok"}

@app.get("/paystack/callback")
async def paystack_browser_callback(request: Request):
    raw_reference = request.query_params.get("reference") or request.query_params.get("trxref") or ""
    reference = html.escape(raw_reference, quote=True)
    return HTMLResponse(
        f"""
        <html><body style="font-family:sans-serif;text-align:center;padding:40px">
            <h2>✅ Payment received</h2>
            <p>Reference: {reference}</p>
            <p>You can close this tab and return to the chat where you placed
               your order. Your payment is being confirmed there.</p>
        </body></html>
        """,
        headers=SECURITY_HEADERS,
    )


@app.post("/webhook/paystack")
async def paystack_webhook(request: Request):
    body = await request.body()
    signature = request.headers.get("x-paystack-signature", "")
    if not PAYSTACK_SECRET_KEY:
        logger.warning("Paystack webhook received but PAYSTACK_SECRET_KEY is unset")
        return JSONResponse({"status": "paystack not configured"}, status_code=401)

    expected_signature = hmac.new(
        PAYSTACK_SECRET_KEY.encode(), body, hashlib.sha512
    ).hexdigest()

    if not signature or not hmac.compare_digest(signature, expected_signature):
        logger.warning("Invalid Paystack webhook signature")
        return JSONResponse({"status": "invalid signature"}, status_code=401)

    try:
        event = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        logger.warning("Paystack webhook body was not valid JSON")
        return JSONResponse({"status": "invalid json"}, status_code=400)
    if not isinstance(event, dict):
        return JSONResponse({"status": "invalid json"}, status_code=400)

    event_data = event.get("data") if isinstance(event.get("data"), dict) else {}
    reference = event_data.get("reference")

    try:
        if event.get("event") == "bank.transfer.rejected":
            if not reference:
                return {"status": "missing reference"}
            payment = supabase.table("payments").select("order_id, restaurant_id").eq("paystack_reference", reference).execute()
            if not payment.data:
                logger.info("Ignoring unknown rejected Paystack transfer reference=%s", reference)
                return {"status": "ignored"}
            row = payment.data[0]
            supabase.table("payments").update({"status": "rejected"}).eq("order_id", row.get("order_id")).eq("restaurant_id", row.get("restaurant_id")).eq("status", "pending").execute()
            order = supabase.table("orders").select("telegram_user_id, customer_contact, order_channel, restaurant_id").eq("id", row.get("order_id")).eq("restaurant_id", row.get("restaurant_id")).execute()
            if order.data:
                channel = order.data[0].get("order_channel")
                target_bot = await get_bot_for_order(order.data[0])
                await notify_order_customer(target_bot, order.data[0], f"Your transfer was rejected, most commonly because the amount was wrong. Please check the amount or contact the restaurant. {transfer_customer_wording(channel, 'restart')}")
            logger.info("Rejected Paystack transfer reference=%s", reference)
            return {"status": "ok"}
        if event.get("event") != "charge.success":
            return {"status": "ignored"}
        if not reference:
            return {"status": "missing reference"}
        return await confirm_paystack_payment(reference, "webhook", event_data)
    except Exception as exc:
        # 500 makes Paystack retry. Confirmation is idempotent; log the safe
        # reference only, never provider bodies or credentials.
        logger.error("Paystack webhook confirmation failed reference=%s: %s", reference, exc, exc_info=True)
        return JSONResponse({"status": "error"}, status_code=500)


def _optional_kobo(value) -> int | None:
    """Read an optional Paystack kobo field defensively; never trust its type."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError, ArithmeticError):
        return None


def _alert_customer_text(order_data: dict) -> str:
    """One safe staff-alert representation of a customer, per channel."""
    if order_data.get("order_channel") == "whatsapp":
        return tg_escape(str(order_data.get("customer_contact") or "unknown"))
    name = order_data.get("customer_name") or "Customer"
    telegram_id = order_data.get("telegram_user_id")
    if telegram_id:
        return f'<a href="tg://user?id={telegram_id}">{tg_escape(name)}</a>'
    return tg_escape(name)


async def _claim_late_payment_and_alert(reference: str, payment: dict) -> bool:
    """Claim a late charge.success once and alert the manager/kitchen group."""
    status = payment.get("status")
    if status in {"late_payment", "reviewed", "refund_pending", "refunded"}:
        # Already handled: keep repeat webhooks out of the normal confirm path.
        return True
    order_id = reference
    order_check = supabase.table("orders").select("order_status").eq("id", order_id).execute()
    order_status = (order_check.data or [{}])[0].get("order_status")
    if status != "expired" and order_status != "cancelled":
        return False
    claim = supabase.table("payments").update({
        "status": "late_payment", "refund_reference": "late_payment",
    }).eq("paystack_reference", reference)
    if payment.get("restaurant_id"):
        claim = claim.eq("restaurant_id", payment["restaurant_id"])
    claimed = claim.eq("status", status).select("order_id").execute()
    if not claimed.data:
        return False

    order_result = supabase.table("orders").select(
        "id, telegram_user_id, customer_name, customer_contact, order_channel, restaurant_id, "
        "total_amount, payment_method, restaurants(kitchen_chat_id, manager_telegram_id, "
        "whatsapp_phone_number_id, whatsapp_access_token)"
    ).eq("id", order_id).execute()
    order_data = order_result.data[0] if order_result.data else {}
    restaurant = order_data.get("restaurants") or {}
    target = restaurant.get("manager_telegram_id") or restaurant.get("kitchen_chat_id")
    if target:
        target_bot = await get_bot_for_order(order_data)
        amount = Decimal(str(
            payment.get("charged_amount") or payment.get("amount") or order_data.get("total_amount") or 0
        ))
        method = "Instant transfer" if payment.get("channel") == "transfer" else "Card"
        short_id = str(order_id).replace("-", "")[:4].upper()
        alert = (
            f"⏰ <b>Late payment — #{short_id}</b>\n"
            f"Amount: ₦{amount:,.2f}\n"
            f"Method: {tg_escape(method)} | Channel: {tg_escape(order_data.get('order_channel') or 'unknown').title()}\n"
            f"Order: {tg_escape(order_status or 'cancelled')}\n"
            f"Customer: {_alert_customer_text(order_data)}\n"
            f"Reference: <code>{tg_escape(reference)}</code>"
        )
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Refund", callback_data=f"pslaterefund_{reference}"),
            InlineKeyboardButton(text="Dismiss", callback_data=f"pslatedismiss_{reference}"),
        ]])
        try:
            await target_bot.send_message(int(target), alert, reply_markup=keyboard)
        except Exception:
            logger.exception("Late payment alert failed order_id=%s", order_id)
    return True


async def _post_confirm_step(name: str, order_id: str, reference: str, func, *args, **kwargs):
    """Run one post-confirmation step; a failure must not block the others."""
    try:
        return await func(*args, **kwargs)
    except Exception as exc:
        logger.error(
            "Post-confirmation step %s failed order_id=%s reference=%s: %s",
            name, order_id, reference, exc, exc_info=True,
        )
        return None


async def _load_confirmed_order(order_id: str) -> dict:
    order_result = supabase.table("orders").select(
        "id, restaurant_id, telegram_user_id, customer_name, customer_contact, order_channel, "
        "total_amount, restaurants(kitchen_chat_id, manager_telegram_id, "
        "whatsapp_phone_number_id, whatsapp_access_token)"
    ).eq("id", order_id).execute()
    return order_result.data[0] if order_result.data else {}


async def _find_stock_conflicts(order_id: str, restaurant_id: str | None) -> list[dict]:
    """Items that cannot be fulfilled from current stock, tenant-scoped.

    ``order_items`` has no ``restaurant_id`` column: the tenant is verified on
    the parent order first, then its lines are read by ``order_id`` only.
    """
    if restaurant_id:
        owner = supabase.table("orders").select("id").eq(
            "id", order_id
        ).eq("restaurant_id", restaurant_id).execute()
        if not owner.data:
            return []
    rows = supabase.table("order_items").select(
        "menu_item_id, quantity, menu_items(name, inventory_count, track_inventory, is_available)"
    ).eq("order_id", order_id).execute().data or []
    shortages = []
    for row in rows:
        item = row.get("menu_items") or {}
        if isinstance(item, list):
            item = item[0] if item else {}
        if not isinstance(item, dict):
            continue
        requested = int(row.get("quantity") or 0)
        available = int(item.get("inventory_count") or 0)
        tracked = bool(item.get("track_inventory"))
        if item.get("is_available") is False or (tracked and requested > available):
            shortages.append({
                "name": item.get("name") or "Item",
                "requested": requested,
                "available": available,
            })
    return shortages


async def _claim_stock_conflict(reference: str, restaurant_id: str | None) -> bool:
    """Atomically claim the confirmed payment for a one-time conflict alert."""
    claim = supabase.table("payments").update({
        "status": "needs_review", "refund_reference": "stock_conflict",
    }).eq("paystack_reference", reference).eq("status", "confirmed")
    if restaurant_id:
        claim = claim.eq("restaurant_id", restaurant_id)
    return bool(claim.select("order_id").execute().data)


async def _send_stock_conflict_alert(target_bot, kitchen_chat_id, order_data: dict,
                                     shortages: list[dict], reference: str,
                                     deduction_error: Exception | None = None):
    if not kitchen_chat_id:
        return
    lines = [
        f"• {tg_escape(item.get('name') or 'Item')}: asked {item.get('requested', 0)}, "
        f"has {item.get('available', 0)}"
        for item in shortages or []
    ]
    if deduction_error:
        lines.append("• Inventory deduction could not be applied")
    if not lines:
        lines.append("• Stock could not be reserved for this order")
    items = ", ".join(
        f"{item.get('quantity') or 0} x {(item.get('menu_items') or {}).get('name', 'Item')}"
        for item in order_data.get("order_items") or []
    ) or "No item details"
    short_id = str(order_data.get("id") or reference).replace("-", "")[:4].upper()
    alert = (
        f"⚠️ <b>Stock conflict — #{short_id}</b>\n\n"
        f"Shortages:\n" + "\n".join(lines) + "\n\n"
        f"Order: {tg_escape(items)}\n"
        f"Total: ₦{Decimal(str(order_data.get('total_amount') or 0)):,.2f}\n"
        f"Customer: {_alert_customer_text(order_data)}\n"
        f"Reference: <code>{tg_escape(reference)}</code>"
    )
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Fulfil anyway", callback_data=f"psfulfil_{reference}"),
        InlineKeyboardButton(text="Full refund", callback_data=f"psfullrefund_{reference}"),
    ]])
    try:
        await target_bot.send_message(int(kitchen_chat_id), alert, reply_markup=keyboard)
    except Exception:
        logger.exception("Stock conflict alert failed order_id=%s", order_data.get("id"))


async def run_post_confirmation_flow(order_id: str, reference: str | None = None,
                                     order_data: dict | None = None, target_bot=None) -> dict:
    """Kitchen first, then customer/receipt/board, each step independently guarded."""
    ref = reference or order_id
    if order_data is None:
        order_data = await _post_confirm_step(
            "load_order", order_id, ref, _load_confirmed_order, order_id
        ) or {}
    restaurant_id = order_data.get("restaurant_id")
    if target_bot is None:
        target_bot = await _post_confirm_step(
            "resolve_bot", order_id, ref, get_bot_for_order, order_data
        ) or bot

    # The kitchen must be notified before the optional receipt/board steps.
    await _post_confirm_step(
        "kitchen_notification", order_id, ref,
        send_order_to_kitchen_from_db, target_bot, order_id,
    )
    await _post_confirm_step(
        "customer_notice", order_id, ref, notify_order_customer, target_bot, order_data,
        f"✅ Your payment for order #{str(order_id).replace('-', '')[:4].upper()} has been confirmed. "
        "Your order has been sent to the kitchen. 🍳",
    )
    telegram_id = order_data.get("telegram_user_id")
    if telegram_id and await is_staff(supabase, user_id=telegram_id):
        logger.info(
            "Skipping Paystack receipt for staff telegram_user_id=%s order_id=%s",
            telegram_id, order_id,
        )
    else:
        await _post_confirm_step(
            "receipt", order_id, ref, send_order_receipt, target_bot, order_data, order_id,
        )
    await _post_confirm_step(
        "board_refresh", order_id, ref, refresh_kitchen_order_board, target_bot, restaurant_id,
    )
    return order_data


def _paystack_added_fee_note(data: dict, paid_kobo, flow: str) -> dict | None:
    """Spot Paystack charging roughly one fee above its own requested amount."""
    requested = _optional_kobo(data.get("requested_amount"))
    fees = _optional_kobo(data.get("fees"))
    if requested is None and fees is not None and paid_kobo is not None:
        requested = paid_kobo - fees
    if requested is None or paid_kobo is None or paid_kobo <= requested:
        return None
    extra = paid_kobo - requested
    # "About the fee" allows rounding and a small pricing difference.
    tolerance = 200  # kobo
    fee_on_requested = int((paystack_fee(Decimal(requested) / 100, flow) * 100).to_integral_value())
    fee_on_paid = int((paystack_fee(Decimal(paid_kobo) / 100, flow) * 100).to_integral_value())
    looks_like_fee = (
        abs(extra - fee_on_requested) <= tolerance
        or abs(extra - fee_on_paid) <= tolerance
        or (fees is not None and abs(extra - fees) <= tolerance)
    )
    if not looks_like_fee:
        return None
    return {
        "requested_kobo": requested,
        "extra_kobo": extra,
        "note": (
            f"Paystack added ₦{Decimal(extra) / 100:,.2f} on top of the requested amount. "
            "Check the Paystack dashboard fee settings."
        ),
    }


async def _check_paystack_fee_drift(data: dict, payment: dict, order_id: str,
                                    channel: str, flow: str) -> None:
    """Tell the platform owner once/day/method if Paystack's fee changed."""
    try:
        actual_kobo = _optional_kobo(data.get("fees"))
        stored_fee = payment.get("fee")
        if actual_kobo is None or stored_fee is None:
            return
        computed_kobo = int((Decimal(str(stored_fee)) * 100).to_integral_value())
        if abs(actual_kobo - computed_kobo) <= 100:
            return
        now = time.monotonic()
        previous = _fee_drift_alerted_at.get(flow)
        if previous is not None and now - previous < FEE_DRIFT_ALERT_WINDOW_SECONDS:
            return
        _fee_drift_alerted_at[flow] = now
        logger.warning(
            "Paystack fee differs from configured rate order_id=%s channel=%s method=%s "
            "computed_fee_kobo=%s actual_fee_kobo=%s",
            order_id, channel, flow, computed_kobo, actual_kobo,
        )
        if not ADMIN_TELEGRAM_ID:
            return
        channel_label = {"whatsapp": "WhatsApp", "telegram": "Telegram"}.get(
            str(channel or "").lower(), str(channel or "unknown")
        )
        alert = (
            "⚠️ Paystack fee drift\n"
            f"Channel: {tg_escape(channel_label)}\n"
            f"Method: {tg_escape('Instant transfer' if flow == 'transfer' else 'Card')}\n"
            f"Order id: {tg_escape(str(order_id))}\n"
            f"Our computed fee: ₦{Decimal(computed_kobo) / 100:,.2f}\n"
            f"Paystack actual fee: ₦{Decimal(actual_kobo) / 100:,.2f}\n"
            "Paystack fee differs from the configured rate. Check the Paystack pricing "
            "constants in the shared charge helper."
        )
        await bot.send_message(int(ADMIN_TELEGRAM_ID), alert)
    except Exception:
        logger.exception("Paystack fee drift check failed order_id=%s", order_id)


async def confirm_paystack_payment(reference: str, source: str, webhook_data: dict | None = None):
    """Idempotently release a verified Paystack order to the kitchen.

    Webhooks already carry a Paystack-signed payload; a customer status check
    calls this with no payload and therefore verifies the reference upstream.
    """
    data = webhook_data or {}
    if not webhook_data:
        try:
            client = http_clients.get_paystack_client()
            response = await client.get(
                f"https://api.paystack.co/transaction/verify/{reference}",
                headers={"Authorization": f"Bearer {PAYSTACK_SECRET_KEY}"},
                timeout=httpx.Timeout(15.0, connect=5.0),
            )
            payload = response.json()
            data = payload.get("data") if isinstance(payload, dict) else {}
        except (httpx.HTTPError, TimeoutError):
            logger.warning("Paystack status verification failed reference=%s", reference)
            return {"status": "unavailable"}
    if not isinstance(data, dict) or str(data.get("reference") or reference) != reference:
        return {"status": "invalid reference"}
    if webhook_data is None and data.get("status") not in {"success", "successful"}:
        return {"status": "pending"}

    order_id = reference
    # The stored charged amount is authoritative (it includes the Paystack fee).
    # Legacy rows without it fall back to the old order-total behaviour.
    payment_row = supabase.table("payments").select(
        "charged_amount, amount, restaurant_id, status, channel, order_total, fee, commission"
    ).eq("paystack_reference", reference).execute()
    payment = payment_row.data[0] if payment_row.data else {}
    expected_kobo = None
    for candidate in (payment.get("charged_amount"), payment.get("amount")):
        try:
            if candidate is not None:
                expected_kobo = int((Decimal(str(candidate)) * 100).to_integral_value())
                break
        except Exception:
            expected_kobo = None
    if expected_kobo is None:
        legacy = supabase.table("orders").select("total_amount").eq("id", order_id).execute()
        try:
            expected_kobo = int((Decimal(str((legacy.data or [{}])[0].get("total_amount") or 0)) * 100).to_integral_value())
        except Exception:
            expected_kobo = None
    received_kobo = data.get("amount")
    currency = data.get("currency")
    if expected_kobo is not None and (currency != "NGN" or not isinstance(received_kobo, int) or received_kobo != expected_kobo):
        # Claim review once: repeated webhooks must not repeat staff alerts.
        claim = supabase.table("payments").update({"status": "needs_review"}).eq("paystack_reference", reference)
        if payment.get("restaurant_id"):
            claim = claim.eq("restaurant_id", payment["restaurant_id"])
        claimed = claim.eq("status", "pending").select("order_id").execute()
        if claimed.data:
            order_result = supabase.table("orders").select("telegram_user_id, customer_name, customer_contact, order_channel, restaurant_id, total_amount, payment_method, order_items(quantity, menu_items(name)), restaurants(kitchen_chat_id, manager_telegram_id, whatsapp_phone_number_id, whatsapp_access_token)").eq("id", order_id).execute()
            order_data = order_result.data[0] if order_result.data else {}
            target_bot = await get_bot_for_order(order_data)
            restaurant = order_data.get("restaurants") or {}
            target = restaurant.get("manager_telegram_id") or restaurant.get("kitchen_chat_id")
            received = Decimal(str(received_kobo or 0)) / 100
            expected = Decimal(expected_kobo) / 100
            difference = abs(expected - received)
            direction = "UNDERPAID" if received < expected else "OVERPAID"
            rail = "Instant transfer" if payment.get("channel") == "transfer" else "Card"
            added_fee = _paystack_added_fee_note(data, received_kobo, payment.get("channel") or "card")
            if added_fee:
                logger.error(
                    "Paystack added fee above requested amount order_id=%s reference=%s channel=%s "
                    "requested_kobo=%s paid_kobo=%s extra_kobo=%s",
                    order_id, reference, payment.get("channel") or "card",
                    added_fee["requested_kobo"], received_kobo, added_fee["extra_kobo"],
                )
            items = ", ".join(f"{item.get('quantity') or 0} x {(item.get('menu_items') or {}).get('name', 'Item')}" for item in order_data.get("order_items") or []) or "No item details"
            if order_data.get("order_channel") == "whatsapp":
                customer = tg_escape(" / ".join(filter(None, [order_data.get("customer_name"), order_data.get("customer_contact")])) or "unknown")
            else:
                name = order_data.get("customer_name") or "Customer"
                telegram_id = order_data.get("telegram_user_id")
                customer = f'<a href="tg://user?id={telegram_id}">{tg_escape(name)}</a>' if telegram_id else tg_escape(name)
            if target:
                alert = (
                    f"⚠️ <b>Payment mismatch — #{order_id.replace('-', '')[:4].upper()}</b>\n"
                    f"{direction}: expected ₦{expected:,.2f}; received ₦{received:,.2f}; difference ₦{difference:,.2f}\n"
                    f"Method: {tg_escape(rail)} | Channel: {tg_escape(order_data.get('order_channel', 'unknown')).title()}\n"
                    f"Reference: <code>{tg_escape(reference)}</code>\n"
                    f"Items: {tg_escape(items)}\nTotal: ₦{Decimal(str(order_data.get('total_amount') or 0)):,.2f}\n"
                    f"Customer: {customer}"
                )
                if added_fee:
                    alert += "\n" + added_fee["note"]
                keyboard = InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="Accept & prepare", callback_data=f"psaccept_{reference}"),
                    InlineKeyboardButton(text="Refund received amount", callback_data=f"psmrefund_{reference}_{int(received_kobo or 0)}"),
                ]])
                await target_bot.send_message(target, alert, reply_markup=keyboard)
            await notify_order_customer(target_bot, order_data, "We received an amount different from the expected total. The restaurant will contact you.")
        return {"status": "needs_review"}
    # A successful charge that arrives after expiry/cancellation is not an order
    # to release. Claim it once, alert staff, and leave the order untouched.
    if await _claim_late_payment_and_alert(reference, payment):
        return {"status": "late_payment"}
    # Idempotency check: see if we've already processed this order's payment before doing any updates or notifications.
    current = supabase.table("orders").select("payment_status").eq("id", order_id).execute()
    if current.data and current.data[0]["payment_status"] == "confirmed":
        return {"status": "already processed"}  # stop here — avoid double-firing kitchen/receipt

    # Mark payment as confirmed in DB
    supabase.table("orders").update({"payment_status": "confirmed"}).eq("id", order_id).execute()
    payment_update = supabase.table("payments").update({
        "status": "confirmed",
        "paystack_reference": data.get("reference") or reference
    }).eq("order_id", order_id).eq("provider", "Paystack")
    if payment.get("restaurant_id"):
        payment_update = payment_update.eq("restaurant_id", payment["restaurant_id"])
    payment_update.execute()

    # Load channel and restaurant details for kitchen work and customer notification.
    order_result = supabase.table("orders")\
        .select("telegram_user_id, customer_name, customer_contact, order_channel, restaurant_id, restaurants(kitchen_chat_id, whatsapp_phone_number_id, whatsapp_access_token)")\
        .eq("id", order_id).execute()

    order_data = order_result.data[0] if order_result.data else {}
    restaurant_id = order_data.get("restaurant_id")
    kitchen_chat_id = (order_data.get("restaurants") or {}).get("kitchen_chat_id")

    # Resolve the correct Bot instance for this order (delivery bots vs main bot)
    try:
        target_bot = await get_bot_for_order(order_data)
    except Exception:
        target_bot = bot

    # Every step after the atomic claim is isolated: one failure must not stop
    # the kitchen notification or the remaining customer/board work.
    try:
        shortages = await _find_stock_conflicts(order_id, restaurant_id)
    except Exception as exc:
        logger.error(
            "Post-confirmation step stock_check failed order_id=%s reference=%s: %s",
            order_id, reference, exc, exc_info=True,
        )
        shortages = []

    deduction_error = None
    low_stock_items = []
    try:
        low_stock_items = await deduct_inventory_for_order(order_id) or []
    except Exception as exc:
        deduction_error = exc
        logger.error(
            "Post-confirmation step inventory_deduction failed order_id=%s reference=%s: %s",
            order_id, reference, exc, exc_info=True,
        )

    if shortages or deduction_error:
        claimed = await _post_confirm_step(
            "stock_conflict_claim", order_id, reference,
            _claim_stock_conflict, reference, restaurant_id,
        )
        if claimed:
            await _post_confirm_step(
                "stock_conflict_alert", order_id, reference,
                _send_stock_conflict_alert, target_bot, kitchen_chat_id,
                order_data, shortages, reference, deduction_error,
            )
            await _post_confirm_step(
                "stock_conflict_customer_notice", order_id, reference,
                notify_order_customer, target_bot, order_data,
                "An item in your order just ran out. The restaurant is reviewing and will contact you shortly.",
            )
            return {"status": "stock_conflict"}

    await _post_confirm_step(
        "restock_alert", order_id, reference,
        send_restock_alert, target_bot, restaurant_id, kitchen_chat_id, low_stock_items,
    )
    await run_post_confirmation_flow(
        order_id, reference=reference, order_data=order_data, target_bot=target_bot,
    )

    # Owner-only rate check; never allowed to turn a confirmation into a failure.
    try:
        asyncio.create_task(_check_paystack_fee_drift(
            data, payment, order_id, order_data.get("order_channel") or "unknown",
            payment.get("channel") or "card",
        ))
    except Exception as exc:
        logger.error(
            "Post-confirmation step fee_drift_check failed order_id=%s reference=%s: %s",
            order_id, reference, exc, exc_info=True,
        )
    return {"status": "ok"}


async def accept_paystack_mismatch(reference: str) -> dict:
    """Claim an amount review once, then release its order through the usual work."""
    claimed = supabase.table("payments").update({"status": "confirmed"}).eq(
        "paystack_reference", reference).eq("status", "needs_review").select("order_id, restaurant_id").execute()
    if not claimed.data:
        return {"status": "already_handled"}
    payment = claimed.data[0]
    order_id = payment["order_id"]
    logger.info("Paystack amount mismatch accepted by restaurant reference=%s", reference)
    order_updated = supabase.table("orders").update({"payment_status": "confirmed"}).eq(
        "id", order_id).eq("restaurant_id", payment["restaurant_id"]).eq("payment_status", "pending").select("id").execute()
    if not order_updated.data:
        return {"status": "already_handled"}
    order_result = supabase.table("orders").select(
        "telegram_user_id, customer_contact, order_channel, restaurant_id, order_status, order_type, dispatch_sent_at, payment_method, payment_status, restaurants(kitchen_chat_id, whatsapp_phone_number_id, whatsapp_access_token)"
    ).eq("id", order_id).eq("restaurant_id", payment["restaurant_id"]).execute()
    order = order_result.data[0] if order_result.data else {}
    target_bot = await get_bot_for_order(order)
    kitchen = (order.get("restaurants") or {}).get("kitchen_chat_id")
    try:
        await send_order_to_kitchen_from_db(target_bot, order_id)
        low_stock_items = await deduct_inventory_for_order(order_id)
        await send_restock_alert(target_bot, payment["restaurant_id"], kitchen, low_stock_items)
        await notify_order_customer(target_bot, order, build_order_status_text(order, {"status": "confirmed"}, order.get("order_channel") or "telegram"))
        telegram_id = order.get("telegram_user_id")
        if telegram_id and await is_staff(supabase, user_id=telegram_id):
            logger.info(
                "Skipping Paystack review receipt for staff telegram_user_id=%s order_id=%s",
                telegram_id, order_id,
            )
        else:
            await send_order_receipt(target_bot, order, order_id)
    except Exception:
        logger.exception("Post-review confirmation work failed order_id=%s", order_id)
    return {"status": "ok", "order_id": order_id}


async def refund_paystack_payment(reference: str, amount=None, *,
                                  customer_message: str | None = None,
                                  expected_status: str | None = None,
                                  expected_marker: str | None = None):
    """Atomically claim and submit a Paystack refund; safe against double taps.

    ``expected_status``/``expected_marker`` let a single-use alert button hand
    its claim straight to this helper; ``customer_message`` keeps the wording
    specific to the situation that triggered the refund.
    """
    payment_result = supabase.table("payments").select(
        "order_id, restaurant_id, amount, charged_amount, status, paystack_reference, refund_reference, orders(telegram_user_id, customer_contact, order_channel, restaurants(whatsapp_phone_number_id, whatsapp_access_token))"
    ).eq("paystack_reference", reference).execute()
    payment = payment_result.data[0] if payment_result.data else None
    if not payment or payment.get("status") in {"refund_pending", "refunded"}:
        return {"status": "already_handled"}
    if expected_status and payment.get("status") != expected_status:
        return {"status": "already_handled"}
    if expected_marker and payment.get("refund_reference") != expected_marker:
        return {"status": "already_handled"}
    claim = supabase.table("payments").update({"status": "refund_pending"}).eq(
        "paystack_reference", reference).eq("restaurant_id", payment.get("restaurant_id")).neq(
        "status", "refund_pending").neq("status", "refunded")
    if expected_status:
        claim = claim.eq("status", expected_status)
    if expected_marker:
        claim = claim.eq("refund_reference", expected_marker)
    claimed = claim.select("order_id").execute()
    if not claimed.data:
        logger.warning(
            "Paystack refund failed reference=%s stage=claim_failed http_status=%s message=%s code=%s",
            reference, None, None, None,
        )
        return {"status": "already_handled"}
    # Refund what the customer actually paid. Paystack does not return its
    # processing fee, so the fee portion cannot be recovered on a refund.
    default_refund = payment.get("charged_amount") if payment.get("charged_amount") is not None else payment.get("amount")
    refund_amount = Decimal(str(amount if amount is not None else default_refund or 0))
    failure_stage = "network_error"
    http_status = None
    provider_message = None
    provider_code = None
    try:
        client = http_clients.get_paystack_client()
        payload = {"transaction": reference}
        if amount is not None:
            payload["amount"] = int((refund_amount * 100).to_integral_value())
        response = await client.post(
            "https://api.paystack.co/refund",
            headers={"Authorization": f"Bearer {PAYSTACK_SECRET_KEY}", "Content-Type": "application/json"},
            json=payload,
            timeout=httpx.Timeout(20.0, connect=5.0),
        )
        data = response.json()
        http_status = response.status_code
        refund = data.get("data") if isinstance(data, dict) else {}
        if response.status_code >= 300 or not data.get("status"):
            failure_stage = "api_error"
            provider_message = data.get("message") if isinstance(data, dict) else None
            provider_code = data.get("code") if isinstance(data, dict) else None
            raise RuntimeError("Paystack refund request rejected")
        supabase.table("payments").update({"status": "refunded", "refund_reference": refund.get("reference"), "refunded_at": datetime.now(pytz.utc).isoformat()}).eq("paystack_reference", reference).eq("restaurant_id", payment.get("restaurant_id")).execute()
        order = payment.get("orders") or {}
        notice = customer_message or (
            f"Your refund of ₦{refund_amount:,.0f} has been initiated. "
            f"It can take a few business days to reach your account. "
            f"{transfer_customer_wording(order.get('order_channel'), 'restart')}"
        )
        try:
            await notify_order_customer(await get_bot_for_order(order), order, notice)
        except Exception:
            logger.exception("Refund customer notification failed reference=%s", reference)
        return {"status": "ok"}
    except (httpx.HTTPError, TimeoutError):
        failure_stage = "network_error"
        # Release the claim for staff retry; deliberately never include provider body/secret in logs.
        supabase.table("payments").update({"status": payment.get("status") or "needs_review"}).eq("paystack_reference", reference).eq("restaurant_id", payment.get("restaurant_id")).eq("status", "refund_pending").execute()
        logger.warning("Paystack refund failed reference=%s stage=%s http_status=%s message=%s code=%s", reference, failure_stage, http_status, provider_message, provider_code)
        return {"status": "failed"}
    except Exception:
        supabase.table("payments").update({"status": payment.get("status") or "needs_review"}).eq("paystack_reference", reference).eq("restaurant_id", payment.get("restaurant_id")).eq("status", "refund_pending").execute()
        logger.warning("Paystack refund failed reference=%s stage=%s http_status=%s message=%s code=%s", reference, failure_stage, http_status, provider_message, provider_code)
        return {"status": "failed"}


async def expire_pending_transfer_accounts():
    """Reconcile expired temporary accounts before atomically cancelling them."""
    cutoff = (datetime.now(pytz.utc) - timedelta(minutes=5)).isoformat()
    result = supabase.table("payments").select("order_id, restaurant_id, paystack_reference, orders(telegram_user_id, customer_contact, order_channel)").eq("provider", "Paystack").eq("channel", "transfer").eq("status", "pending").lt("expires_at", cutoff).execute()
    for payment in result.data or []:
        reference = payment.get("paystack_reference")
        if not reference:
            continue
        if (await confirm_paystack_payment(reference, "expiry")).get("status") == "ok":
            continue
        claimed = supabase.table("payments").update({"status": "expired"}).eq("order_id", payment.get("order_id")).eq("restaurant_id", payment.get("restaurant_id")).eq("status", "pending").select("order_id").execute()
        if not claimed.data:
            continue
        order = payment.get("orders") or {}
        try:
            if order.get("order_channel") == "whatsapp":
                await cancel_pending_order(bot, payment.get("order_id"), customer_contact=order.get("customer_contact"), restaurant_id=payment.get("restaurant_id"), allow_unconfirmed_online=True)
            else:
                await cancel_pending_order(bot, payment.get("order_id"), telegram_user_id=order.get("telegram_user_id"), allow_unconfirmed_online=True)
            await notify_order_customer(await get_bot_for_order(order), order, f"Your transfer account expired. {transfer_customer_wording(order.get('order_channel'), 'restart')}")
        except Exception:
            logger.exception("Failed expiring transfer order_id=%s", payment.get("order_id"))


@app.post("/admin/paystack/subaccount/{restaurant_id}")
async def admin_create_paystack_subaccount(restaurant_id: str, request: Request):
    denied = authorize_admin(request)
    if denied:
        return denied

    try:
        subaccount = await create_paystack_subaccount(restaurant_id)
        return {"ok": True, "subaccount_code": subaccount.get("subaccount_code"), "data": subaccount}
    except Exception as e:
        logger.error(f"Failed to create Paystack subaccount for {restaurant_id}: {e}", exc_info=True)
        return {"ok": False, "error": str(e)}


@app.post("/admin/whatsapp/resync-catalog/{restaurant_id}")
async def admin_resync_whatsapp_catalog(restaurant_id: str, request: Request):
    denied = authorize_admin(request)
    if denied:
        return denied
    result = await resync_catalog_availability(restaurant_id, supabase)
    return {"ok": True, **result}


@app.post("/webhook/delivery/{restaurant_id}")
async def delivery_webhook(restaurant_id: str, request: Request):
    if not _telegram_secret_ok(request):
        return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
    delivery_bot = delivery_bots.get(restaurant_id)
    if not delivery_bot:
        return {"ok": False, "error": "unknown restaurant"}
    try:
        data = await request.json()
        update = Update(**data)
        await dp.feed_update(
            bot=delivery_bot,
            update=update,
            delivery_restaurant_id=restaurant_id
        )
    except Exception as e:
        logger.error(f"Error processing delivery webhook for {restaurant_id}: {e}", exc_info=True)


    return {"ok": True}

@app.post("/admin/reload-delivery-bots")
async def reload_delivery_bots(request: Request):
    denied = authorize_admin(request)
    if denied:
        return denied

    restaurants = supabase.table("restaurants")\
        .select("id, delivery_bot_token")\
        .not_.is_("delivery_bot_token", "null")\
        .execute()

    new_ids = set()
    for r in restaurants.data or []:
        rid, token = r["id"], r["delivery_bot_token"]
        new_ids.add(rid)
        if rid not in delivery_bots:
            new_bot = Bot(token=token, default=DefaultBotProperties(parse_mode="HTML"))
            delivery_bots[rid] = new_bot
            await new_bot.set_webhook(f"{FASTAPI_WEBHOOK_URL}/webhook/delivery/{rid}", **_webhook_secret_kwargs())
            logger.info(f"Registered new delivery bot for restaurant {rid}")
            # Menus are per token: the freshly loaded bot needs its own copy.
            asyncio.create_task(apply_command_menus(new_bot))

    removed = [rid for rid in delivery_bots if rid not in new_ids]
    for rid in removed:
        old_bot = delivery_bots.pop(rid)
        try:
            await old_bot.delete_webhook()
            await old_bot.session.close()
        except Exception as e:
            logger.error(f"Failed to clean up bot for {rid}: {e}")

    return {"ok": True, "active_delivery_bots": list(delivery_bots.keys()), "removed": removed}

@app.get("/")
async def root():
    """Health check endpoint"""
    return {"status": f"Ok. Bot is running", "webhook": f"{FASTAPI_WEBHOOK_URL}/webhook"}

async def prune_whatsapp_processed_messages():
    """Delete processed WhatsApp message ids older than 30 days in batches."""
    cutoff = (datetime.now(pytz.utc) - timedelta(days=30)).isoformat()
    removed = 0
    try:
        for _ in range(20):  # hard cap: at most 20,000 rows per run
            rows = supabase.table("whatsapp_processed_messages")\
                .select("message_id")\
                .lt("processed_at", cutoff)\
                .limit(1000)\
                .execute()
            ids = [row.get("message_id") for row in (rows.data or []) if row.get("message_id")]
            if not ids:
                break
            # PostgREST encodes filters in the URL, so delete in smaller chunks.
            for start in range(0, len(ids), 100):
                supabase.table("whatsapp_processed_messages")\
                    .delete()\
                    .in_("message_id", ids[start:start + 100])\
                    .execute()
            removed += len(ids)
            if len(ids) < 1000:
                break
    except Exception:
        logger.exception("Failed to prune whatsapp_processed_messages")
    logger.info("Pruned %s WhatsApp processed message rows older than 30 days", removed)
    return removed


@app.on_event("startup")
async def on_startup():
    await http_clients.start_shared_clients()
    if not WHATSAPP_APP_SECRET:
        logger.warning("WhatsApp signature verification disabled: WHATSAPP_APP_SECRET not set")
    if not TELEGRAM_WEBHOOK_SECRET:
        logger.warning("Telegram webhook secret verification disabled: TELEGRAM_WEBHOOK_SECRET not set")

    await bot.set_webhook(f"{FASTAPI_WEBHOOK_URL}/webhook", **_webhook_secret_kwargs())
    await load_delivery_bots()
    for restaurant_id, dbot in delivery_bots.items():
        await dbot.set_webhook(f"{FASTAPI_WEBHOOK_URL}/webhook/delivery/{restaurant_id}", **_webhook_secret_kwargs())
        logger.info(f"Delivery bot webhook set for restaurant {restaurant_id}")
    # Command menus are cosmetic and make many Telegram calls: run them in the
    # background so a slow API never delays webhook startup. Each bot token has
    # its own command list, including every dedicated delivery bot.
    asyncio.create_task(apply_command_menus(bot))
    for dbot in delivery_bots.values():
        asyncio.create_task(apply_command_menus(dbot))
    print (f"Webhook set to {FASTAPI_WEBHOOK_URL}/webhook")
    # Report a schema that lags behind the deployed code without holding startup.
    asyncio.create_task(check_recent_migration_columns(supabase))
    asyncio.create_task(ping_n8n_periodically())

    # SCHEDULE REPORT
    # max_instances=1 + coalesce=True guarantee the job never runs twice for the
    # same 21:00 fire (no double-send); the conditional cursor advance in
    # send_daily_reports is the belt-and-suspenders guard against overlap.
    scheduler.add_job(
        send_daily_reports,
        CronTrigger(hour=21, minute=00),
        id='daily_reports',
        max_instances=1,
        coalesce=True,
    )
    
    scheduler.add_job(
        send_weekly_reports,
        CronTrigger(day_of_week='mon', hour=8, minute=0),
        id='weekly_reports'
    )

    # SCHEDULE SUBSCRIPTION CHECKS AND REMINDERS
    scheduler.add_job(
        expire_subscriptions,
        CronTrigger(hour=0, minute=5, timezone=pytz.timezone('Africa/Lagos')),
        id='expire_subscriptions'
    )

    scheduler.add_job(
        notify_expiring_subscriptions,
        CronTrigger(hour=9, minute=0, timezone=pytz.timezone('Africa/Lagos')),
        id='expiry_warnings'
    )
    scheduler.add_job(expire_pending_transfer_accounts, IntervalTrigger(minutes=5, timezone=pytz.timezone('Africa/Lagos')), id='expire_paystack_transfers', max_instances=1, coalesce=True)
    scheduler.add_job(
        prune_whatsapp_processed_messages,
        CronTrigger(hour=3, minute=30, timezone=pytz.timezone('Africa/Lagos')),
        id='prune_whatsapp_processed_messages',
        max_instances=1,
        coalesce=True,
    )
    
    scheduler.start()
    logger.info("✅ Scheduler started")
    logger.info("📊 Daily reports: Every day at 09:59 PM")
    logger.info("📊 Weekly reports: Every Monday at 9:00 AM")




@app.on_event("shutdown")
async def on_shutdown():
    await bot.delete_webhook()
    await bot.session.close()
    for dbot in delivery_bots.values():
        await dbot.delete_webhook()
        await dbot.session.close()

    await http_clients.close_shared_clients()

    # SHUTDOWN SCHEDULER
    scheduler.shutdown()
    logger.info("🛑 Scheduler stopped")
