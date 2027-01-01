"""Paystack Charge API support for in-chat bank transfers.

This module deliberately contains no database globals: callers own order creation
and cancellation while both channels share the money, split and HTTP behaviour.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP
import html
import logging
import os
from typing import Any

import httpx

import http_clients


PAYSTACK_API_BASE = "https://api.paystack.co"

# Paystack pricing for Nigeria, local cards and Pay with Transfer, exclusive of
# VAT. Source: https://paystack.com/pricing (verified 2026-11-29). Kept per
# channel so the two rails can diverge later without changing call sites.
FEE_CONFIG: dict[str, dict[str, Decimal]] = {
    "card": {
        "rate": Decimal("0.015"),
        "flat": Decimal("100"),
        "waiver_below": Decimal("2500"),
        "cap": Decimal("2000"),
    },
    "transfer": {
        "rate": Decimal("0.015"),
        "flat": Decimal("100"),
        "waiver_below": Decimal("2500"),
        "cap": Decimal("2000"),
    },
}

KOBO = Decimal("0.01")

# A deploy can reach production before its migration. Only one warning per
# process is needed for each optional column group, even under heavy traffic.
_PAYMENT_LEGACY_WARNING_EMITTED = False


def is_missing_column_error(exc: Exception) -> bool:
    """Recognise PostgreSQL/PostgREST missing-column failures (SQLSTATE 42703)."""
    code = getattr(exc, "code", None)
    if code is not None and str(code) == "42703":
        return True
    text = " ".join(str(part or "") for part in (
        getattr(exc, "message", None), getattr(exc, "details", None), exc,
    )).lower()
    return "42703" in text or "does not exist" in text


class PaystackAmountMismatch(RuntimeError):
    """The kobo about to be sent differs from the stored payment row amount."""


@dataclass(frozen=True)
class PaystackCharge:
    """Money for one Paystack charge: Decimal naira plus the kobo sent to Paystack."""
    channel: str
    order_total: Decimal
    commission: Decimal
    paystack_fee: Decimal
    charged_amount: Decimal
    transaction_charge: Decimal
    subaccount_share: Decimal
    order_total_kobo: int
    commission_kobo: int
    paystack_fee_kobo: int
    charged_amount_kobo: int
    transaction_charge_kobo: int
    subaccount_share_kobo: int


def _channel_key(channel: Any) -> str:
    value = str(channel or "").strip().lower()
    if value in {"transfer", "bank_transfer", "bank transfer", "instant_transfer", "instant-transfer", "bank"}:
        return "transfer"
    return "card"


def _ceil_kobo(value: Decimal) -> Decimal:
    return value.quantize(KOBO, rounding=ROUND_CEILING)


def _round_kobo(value: Decimal) -> Decimal:
    return value.quantize(KOBO, rounding=ROUND_HALF_UP)


def _as_decimal(value: Any) -> Decimal:
    try:
        return Decimal(str(value if value is not None else 0))
    except (ArithmeticError, TypeError, ValueError):
        return Decimal("0")


def paystack_fee(amount: Any, channel: str = "card") -> Decimal:
    """Fee Paystack takes on a charged amount, rounded up to the next kobo."""
    cfg = FEE_CONFIG[_channel_key(channel)]
    value = _as_decimal(amount)
    if value < cfg["waiver_below"]:
        fee = value * cfg["rate"]
    else:
        fee = min(value * cfg["rate"] + cfg["flat"], cfg["cap"])
    return _ceil_kobo(fee)


def _gross_up(order_total: Decimal, channel: str) -> Decimal:
    """Charge A so that A - fee(A) lands on the order total (within one kobo)."""
    cfg = FEE_CONFIG[_channel_key(channel)]
    denominator = Decimal("1") - cfg["rate"]
    a1 = _ceil_kobo(order_total / denominator)
    if a1 < cfg["waiver_below"]:
        charged = a1
    else:
        charged = None
    if charged is None:
        # Rounding A1 up can cross the flat-fee threshold; use the flat-fee
        # formula for the final amount in that case.
        a2 = _ceil_kobo((order_total + cfg["flat"]) / denominator)
        charged = a2 if paystack_fee(a2, channel) < cfg["cap"] else _ceil_kobo(order_total + cfg["cap"])
    # A1/A2 are estimates; verify with the real (ceiled, capped) fee function
    # and move in kobo steps until the customer's net settles on the total.
    for _ in range(20000):
        net = charged - paystack_fee(charged, channel)
        if order_total <= net <= order_total + KOBO:
            return charged
        charged += KOBO if net < order_total else -KOBO
    raise ArithmeticError("Could not gross up Paystack charge to the order total")


def _round_up_whole_naira(order_total: Decimal, channel: str) -> Decimal:
    """Gross up, round A up to the next whole naira, then re-verify with fee(A).

    The kobo-precise gross-up can land just under the order total after the
    ceiling rounding near the ₦2,500 waiver boundary, so keep moving in whole
    naira steps until the real fee function leaves at least the order total.
    """
    amount = _gross_up(order_total, channel).quantize(Decimal("1"), rounding=ROUND_CEILING)
    for _ in range(100000):
        if amount - paystack_fee(amount, channel) >= order_total:
            return amount
        amount += Decimal("1")
    raise ArithmeticError("Could not round Paystack charge up to a whole naira")


def compute_paystack_charge(order_total_decimal: Any, channel: str,
                            commission_percentage: Any = None) -> PaystackCharge:
    """One shared money calculation for card and instant-transfer checkouts."""
    key = _channel_key(channel)
    total = _round_kobo(_as_decimal(order_total_decimal))
    percentage = _as_decimal(commission_percentage)
    commission = _round_kobo(total * percentage / Decimal("100"))
    charged_amount = _round_up_whole_naira(total, key)
    fee = paystack_fee(charged_amount, key)
    fee_kobo = int((fee * 100).to_integral_value())
    commission_kobo = int((commission * 100).to_integral_value())
    # Main account keeps the whole-naira top-up plus commission. The subaccount
    # consequently settles exactly order_total - commission.
    transaction_charge = _round_kobo(charged_amount - total + commission)
    transaction_charge_kobo = int((transaction_charge * 100).to_integral_value())
    subaccount_share_kobo = int((charged_amount * 100).to_integral_value()) - transaction_charge_kobo
    if subaccount_share_kobo != int((total * 100).to_integral_value()) - commission_kobo:
        raise ArithmeticError("Paystack split does not leave the order total for the subaccount")
    return PaystackCharge(
        channel=key,
        order_total=total,
        commission=commission,
        paystack_fee=fee,
        charged_amount=charged_amount,
        transaction_charge=Decimal(transaction_charge_kobo) / 100,
        subaccount_share=Decimal(subaccount_share_kobo) / 100,
        order_total_kobo=int((total * 100).to_integral_value()),
        commission_kobo=commission_kobo,
        paystack_fee_kobo=fee_kobo,
        charged_amount_kobo=int((charged_amount * 100).to_integral_value()),
        transaction_charge_kobo=transaction_charge_kobo,
        subaccount_share_kobo=subaccount_share_kobo,
    )



def _stored_charged_amount_kobo(db, reference: Any, restaurant_id: Any = None,
                                 flow: str | None = None) -> int | None:
    """Read the amount persisted on the payment row, tenant-scoped when possible."""
    def read(columns: str, with_channel: bool = True):
        query = db.table("payments").select(columns).eq(
            "paystack_reference", str(reference)
        )
        if restaurant_id is not None:
            query = query.eq("restaurant_id", restaurant_id)
        if flow is not None and with_channel:
            query = query.eq("channel", flow)
        return (query.limit(1).execute().data or [])

    try:
        rows = read("charged_amount, amount")
    except Exception as exc:
        if not is_missing_column_error(exc):
            raise
        # Older schemas have neither the fee-split columns nor `channel`.
        # `amount` still holds the exact charged amount in the legacy row.
        try:
            rows = read("amount")
        except Exception as nested:
            if not is_missing_column_error(nested):
                raise
            rows = read("amount", with_channel=False)
    if not rows:
        return None
    row = rows[0]
    for candidate in (row.get("charged_amount"), row.get("amount")):
        if candidate is None:
            continue
        try:
            return int((Decimal(str(candidate)) * 100).to_integral_value())
        except (ArithmeticError, TypeError, ValueError):
            continue
    return None


def assert_paystack_amount(db, reference: Any, charge: PaystackCharge, *,
                           restaurant_id: Any = None, customer_channel: str = "telegram",
                           flow: str = "card") -> None:
    """Fail closed unless the kobo we are about to send equals the stored amount.

    Every Paystack initialize/charge call goes through here first. The single INFO
    line per start carries only ids and money, never credentials or provider data.
    """
    amount_kobo = charge.charged_amount_kobo
    stored_kobo = _stored_charged_amount_kobo(db, reference, restaurant_id, flow)
    if stored_kobo != amount_kobo:
        logging.error(
            "Paystack amount assertion failed order_id=%s restaurant_id=%s channel=%s "
            "flow=%s amount_kobo_sent=%s stored_kobo=%s",
            reference, restaurant_id, customer_channel, flow, amount_kobo, stored_kobo,
        )
        raise PaystackAmountMismatch(
            f"Paystack amount {amount_kobo} kobo does not match stored {stored_kobo} kobo"
        )
    logging.info(
        "Paystack payment start order_id=%s order_total=%s fee=%s charged_amount=%s "
        "transaction_charge=%s amount_kobo_sent=%s channel=%s flow=%s",
        reference, charge.order_total, charge.paystack_fee, charge.charged_amount,
        charge.transaction_charge, amount_kobo, customer_channel, flow,
    )


def _naira_text(value: Any) -> str:
    """Whole naira without decimals; keep kobo only when the value has kobo."""
    amount = _as_decimal(value)
    if amount == amount.to_integral_value():
        return f"{int(amount):,}"
    return f"{amount:,.2f}"


def payment_amount_fields(charge: PaystackCharge) -> dict[str, str]:
    """The money columns written with every new Paystack payment row."""
    return {
        "amount": str(charge.charged_amount),
        "charged_amount": str(charge.charged_amount),
        "order_total": str(charge.order_total),
        "fee": str(charge.paystack_fee),
        "commission": str(charge.commission),
    }


def legacy_payment_amount_fields(charge: PaystackCharge) -> dict[str, str]:
    """Pre-migration money columns: `amount` keeps the exact charged amount."""
    return {"amount": str(charge.charged_amount)}


def payment_insert_rows(charge: PaystackCharge, order_id, restaurant_id,
                        subaccount_code, channel: str) -> tuple[dict, dict]:
    """Return (current, legacy) payment rows with the same order and amount."""
    base = {
        "order_id": order_id,
        "restaurant_id": restaurant_id,
        "provider": "Paystack",
        "status": "pending",
        "provider_reference": order_id,
        "paystack_reference": order_id,
        "paystack_subaccount_code": subaccount_code,
    }
    current = {**base, **payment_amount_fields(charge), "channel": channel}
    legacy = {**base, **legacy_payment_amount_fields(charge)}
    return current, legacy


def insert_payment_with_schema_fallback(db, row: dict, legacy_row: dict):
    """Insert a payment row, retrying with older columns if the schema lags.

    The retry is only for a missing-column error (SQLSTATE 42703); any other
    failure is re-raised so callers keep their existing failure handling.
    """
    global _PAYMENT_LEGACY_WARNING_EMITTED
    try:
        return db.table("payments").insert(row).execute()
    except Exception as exc:
        if not is_missing_column_error(exc):
            raise
        if not _PAYMENT_LEGACY_WARNING_EMITTED:
            _PAYMENT_LEGACY_WARNING_EMITTED = True
            logging.warning("Paystack charge columns unavailable, using legacy payment columns")
        return db.table("payments").insert(legacy_row).execute()


def bold_amount(amount_text: str, channel: str) -> str:
    """Bold one already-formatted amount value for its channel only.

    Telegram gets HTML, WhatsApp gets single asterisks, and any other
    channel (for example a plain-text callback alert) gets the bare value.
    Already-bold values are returned unchanged so callers never double-bold.
    """
    text = str(amount_text)
    if channel == "telegram":
        return text if text.startswith("<b>") and text.endswith("</b>") else f"<b>{text}</b>"
    if channel == "whatsapp":
        return text if text.startswith("*") and text.endswith("*") and len(text) > 2 else f"*{text}*"
    return text


def _bold_naira(value: Any, channel: str) -> str:
    return bold_amount(f"₦{_naira_text(value)}", channel)


def build_payment_breakdown_text(charge: PaystackCharge, channel: str = "telegram") -> str:
    """Customer-visible breakdown; figures always come from the shared charge."""
    heading = "<b>Payment breakdown</b>" if channel == "telegram" else "Payment breakdown"
    processing_fee = charge.charged_amount - charge.order_total
    return (
        f"{heading}\n"
        f"Order total: ₦{_naira_text(charge.order_total)}\n"
        f"Payment processing fee (Paystack): ₦{_naira_text(processing_fee)}\n"
        f"Total to pay: {_bold_naira(charge.charged_amount, channel)}"
    )


def transfer_customer_wording(channel: str, purpose: str = "check") -> str:
    """Keep transfer prompts channel-correct and easy to test."""
    if purpose == "restart":
        return "Reply MENU to place your order again." if channel == "whatsapp" else "Scan the restaurant's QR code again or send /start to order again."
    return "Reply STATUS to check, or MENU for options." if channel == "whatsapp" else "Tap Check payment below if you have paid and not yet received confirmation. You can also use /status or /cancel."


def build_order_status_text(order: dict, payment: dict | None, channel: str) -> str:
    """Return one channel-appropriate customer status from current order/payment rows."""
    order = order or {}
    payment = payment or {}
    payment_status = str(payment.get("status") or order.get("payment_status") or "").lower()
    payment_method = str(order.get("payment_method") or "").lower()
    paid_offline = payment_method in {"cash payment", "cash", "pay on delivery"}

    if payment_status != "confirmed" and not paid_offline:
        if payment_status == "pending":
            expires = payment.get("expires_at")
            remaining = ""
            if expires:
                try:
                    expiry = datetime.fromisoformat(str(expires).replace("Z", "+00:00"))
                    if expiry.tzinfo is None:
                        expiry = expiry.replace(tzinfo=timezone.utc)
                    seconds = max(0, int((expiry - datetime.now(timezone.utc)).total_seconds()))
                    remaining = f" Time left: {seconds // 60} minutes."
                except (TypeError, ValueError):
                    pass
            if payment:
                if channel == "whatsapp":
                    return (
                        f"Payment is still pending. Bank: {payment.get('bank_name') or ''}\n"
                        f"Account name: {payment.get('account_name') or ''}\n"
                        f"Account number: {payment.get('account_number') or ''}\n"
                        f"Amount: {_bold_naira(payment.get('charged_amount') or payment.get('amount') or 0, channel)}.{remaining} "
                        f"{transfer_customer_wording(channel)}"
                    )
                bank_name = payment.get("bank_name") or "your transfer bank"
                account_name = payment.get("account_name") or ""
                account_number = payment.get("account_number") or ""
                if channel == "telegram":
                    bank_name = html.escape(str(bank_name), quote=False)
                    account_name = html.escape(str(account_name), quote=False)
                    account_number = html.escape(str(account_number), quote=False)
                return (
                    f"Payment is still pending. Bank: {bank_name}; "
                    f"account: {account_name} {account_number}; "
                    f"amount {_bold_naira(payment.get('charged_amount') or payment.get('amount') or 0, channel)}.{remaining} "
                    f"{transfer_customer_wording(channel)}"
                )
            return "Your payment is still pending."
        if payment_status in {"needs_review", "amount_mismatch"}:
            return "The restaurant is reviewing your payment."
        if payment_status == "rejected":
            return f"This transfer was rejected. Please contact the restaurant. {transfer_customer_wording(channel, 'restart')}"
        if payment_status == "expired":
            return f"This transfer account has expired. {transfer_customer_wording(channel, 'restart')}"
        if payment_status == "cancelled":
            return f"This order was cancelled. {transfer_customer_wording(channel, 'restart')}"
        if payment_status in {"refunded", "refund_pending"}:
            return f"Your refund is being processed or has been initiated. Please allow a few business days for it to reach your account. {transfer_customer_wording(channel, 'restart')}"
        return "The restaurant is reviewing your payment."

    status = str(order.get("order_status") or "pending").lower()
    if status in {"pending", "received"}:
        stage = "We've received your order and the restaurant will start soon."
    elif status == "preparing":
        stage = "Your order is being prepared."
    elif status == "ready" and order.get("order_type") == "delivery" and order.get("dispatch_sent_at"):
        stage = "Your order is on its way."
    elif status == "ready" and order.get("order_type") == "pickup":
        stage = "Your order is ready for pickup."
    elif status == "ready":
        stage = "Your order is ready and will be sent out shortly."
    elif status == "delivered":
        stage = "Your order was delivered."
    elif status == "cancelled":
        stage = "This order was cancelled."
    else:
        stage = "We've received your order and the restaurant will start soon."
    return f"Payment confirmed. {stage}" if payment_status == "confirmed" else stage


def amount_to_kobo(amount: Any) -> int:
    """Convert naira to kobo without binary-float rounding."""
    value = Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return int((value * 100).to_integral_value(rounding=ROUND_HALF_UP))


def transfer_expiry(expiry_minutes: int = 30, now: datetime | None = None) -> str:
    if not 15 <= expiry_minutes <= 8 * 60:
        raise ValueError("Transfer expiry must be between 15 minutes and 8 hours")
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return (now.astimezone(timezone.utc) + timedelta(minutes=expiry_minutes)).isoformat().replace("+00:00", "Z")


def build_transfer_charge_payload(order: dict, restaurant: dict, customer_email: str,
                                  expiry_minutes: int = 30,
                                  charge: PaystackCharge | None = None) -> dict[str, Any]:
    order_id = str(order.get("id") or order.get("order_id") or "")
    if not order_id:
        raise ValueError("Order id is required")
    subaccount = restaurant.get("paystack_subaccount_code")
    if not subaccount:
        raise ValueError("Paystack subaccount is not configured")
    if charge is None:
        total = order.get("total_amount", order.get("amount"))
        charge = compute_paystack_charge(total, "transfer", restaurant.get("commission_percentage"))
    payload = {
        "email": customer_email,
        "amount": charge.charged_amount_kobo,
        "reference": order_id,
        "currency": "NGN",
        "subaccount": subaccount,
        # Main account keeps exactly the fee plus commission; the remainder
        # settles to the restaurant subaccount.
        "transaction_charge": charge.transaction_charge_kobo,
        "bearer": "account",
        "bank_transfer": {"account_expires_at": transfer_expiry(expiry_minutes)},
        "metadata": {
            "order_id": order_id,
            "restaurant_id": str(restaurant.get("id") or order.get("restaurant_id") or ""),
            "channel": str(order.get("order_channel") or order.get("channel") or ""),
        },
    }
    return payload


def parse_transfer_response(result: dict) -> dict | None:
    data = result.get("data") if isinstance(result, dict) else None
    bank = data.get("bank") if isinstance(data, dict) else None
    if not isinstance(data, dict) or not isinstance(bank, dict):
        return None
    required = ("reference", "account_name", "account_number", "account_expires_at")
    if not all(data.get(key) for key in required) or not bank.get("name"):
        return None
    return {
        "reference": data.get("reference"), "status": data.get("status") or "pending",
        "account_name": data.get("account_name"), "account_number": data.get("account_number"),
        "bank_name": bank.get("name"), "expires_at": data.get("account_expires_at"),
    }


async def create_transfer_charge(order: dict, restaurant: dict, customer_email: str, db,
                                 expiry_minutes: int = 30,
                                 charge: PaystackCharge | None = None) -> dict | None:
    """Create a temporary account. A timeout is reconciled once, never retried."""
    secret = os.getenv("PAYSTACK_SECRET_KEY")
    channel = str(order.get("order_channel") or order.get("channel") or "unknown")
    try:
        if charge is None:
            charge = compute_paystack_charge(
                order.get("total_amount", order.get("amount")), "transfer",
                restaurant.get("commission_percentage"),
            )
        payload = build_transfer_charge_payload(order, restaurant, customer_email, expiry_minutes, charge)
    except (ValueError, ArithmeticError, TypeError) as exc:
        stage = "missing_subaccount" if not restaurant.get("paystack_subaccount_code") else "invalid_amount"
        logging.error("Paystack transfer failed stage=%s channel=%s restaurant_id=%s order_id=%s paystack_reference=%s", stage, channel, restaurant.get("id"), order.get("id"), None)
        return None
    reference = payload["reference"]
    if not secret:
        logging.error("Paystack transfer failed stage=paystack_secret_missing channel=%s restaurant_id=%s order_id=%s paystack_reference=%s", channel, restaurant.get("id"), order.get("id"), reference)
        return None
    headers = {"Authorization": f"Bearer {secret}", "Content-Type": "application/json"}
    # Fail closed before the only POST: the amount must come from the shared
    # charge and match the row the confirmation check will compare against.
    assert_paystack_amount(
        db, reference, charge, restaurant_id=restaurant.get("id"),
        customer_channel=channel, flow="transfer",
    )
    try:
        client = http_clients.get_paystack_client()
        response = await client.post(
            f"{PAYSTACK_API_BASE}/charge",
            headers=headers,
            json=payload,
            timeout=httpx.Timeout(20.0, connect=5.0),
        )
        result = response.json()
        parsed = parse_transfer_response(result)
        if response.status_code < 300 and result.get("status") and parsed:
            parsed["charge"] = charge
            return parsed
        stage = "paystack_response_missing_account" if response.status_code < 300 else "paystack_http_error"
        logging.error("Paystack transfer failed stage=%s channel=%s restaurant_id=%s order_id=%s paystack_reference=%s http_status=%s paystack_code=%s paystack_message=%s fbtrace=%s", stage, channel, restaurant.get("id"), order.get("id"), reference, response.status_code, result.get("code"), result.get("message"), result.get("fbtrace_id"))
    except (httpx.HTTPError, TimeoutError):
        # A request may have reached Paystack. Verify exactly once before cancelling.
        try:
            client = http_clients.get_paystack_client()
            response = await client.get(
                f"{PAYSTACK_API_BASE}/transaction/verify/{reference}",
                headers=headers,
                timeout=httpx.Timeout(15.0, connect=5.0),
            )
            verified = response.json()
            parsed = parse_transfer_response(verified)
            if response.status_code < 300 and parsed:
                parsed["charge"] = charge
                return parsed
        except (httpx.HTTPError, TimeoutError):
            pass
        logging.error("Paystack transfer failed stage=paystack_timeout channel=%s restaurant_id=%s order_id=%s paystack_reference=%s", channel, restaurant.get("id"), order.get("id"), reference)
    return None
