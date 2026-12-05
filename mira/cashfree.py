"""Cashfree hosted checkout and signed webhook verification.

Mira never touches card data, wallets, or funds. When API credentials are
present it creates a Cashfree-hosted payment link; otherwise it redirects to a
fixed dashboard form. Both paths stay on Cashfree-owned hosts.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
from typing import Any, Mapping
from urllib import error as urlerror
from urllib import request as urlrequest
from urllib.parse import urlencode, urlsplit

from . import plans, security

APP_ID_ENV_KEY = "MIRA_CASHFREE_APP_ID"
SECRET_KEY_ENV_KEY = "MIRA_CASHFREE_SECRET_KEY"
MODE_ENV_KEY = "MIRA_CASHFREE_MODE"
API_VERSION_ENV_KEY = "MIRA_CASHFREE_API_VERSION"
WEBHOOK_SECRET_ENV_KEY = "MIRA_CASHFREE_WEBHOOK_SECRET"
CURRENCY_ENV_KEY = "MIRA_CASHFREE_CURRENCY"
PHONE_ENV_KEY = "MIRA_CASHFREE_PLACEHOLDER_PHONE"

SANDBOX_BASE_URL = "https://sandbox.cashfree.com/pg"
PRODUCTION_BASE_URL = "https://api.cashfree.com/pg"
ALLOWED_LINK_HOSTS = frozenset({"payments.cashfree.com", "payments-test.cashfree.com"})
DEFAULT_API_VERSION = "2026-01-01"

MONTHLY_FORM_URLS = {
    "plus": "https://payments.cashfree.com/forms/mira-plus-monthly-inr",
    "pro": "https://payments.cashfree.com/forms/mira-pro-monthly-inr",
    "max": "https://payments.cashfree.com/forms/mira-max-monthly-inr",
    "ultra_1000": "https://payments.cashfree.com/forms/mira-ultra-1000-monthly-inr",
    "ultra_2000": "https://payments.cashfree.com/forms/mira-ultra-2000-monthly-inr",
    "ultra_5000": "https://payments.cashfree.com/forms/mira-ultra-5000-monthly-inr",
}
MONTHLY_FORM_ENV_KEYS = {
    "plus": "MIRA_CASHFREE_PLUS_MONTHLY_URL",
    "pro": "MIRA_CASHFREE_PRO_MONTHLY_URL",
    "max": "MIRA_CASHFREE_MAX_MONTHLY_URL",
    "ultra_1000": "MIRA_CASHFREE_ULTRA_1000_MONTHLY_URL",
    "ultra_2000": "MIRA_CASHFREE_ULTRA_2000_MONTHLY_URL",
    "ultra_5000": "MIRA_CASHFREE_ULTRA_5000_MONTHLY_URL",
}
INR_BY_AMOUNT = {
    1_999: "plus",
    9_999: "pro",
    49_999: "max",
    99_999: "ultra_1000",
    199_999: "ultra_2000",
    499_999: "ultra_5000",
}
USD_BY_AMOUNT = {
    20: "plus",
    100: "pro",
    500: "max",
    1_000: "ultra_1000",
    2_000: "ultra_2000",
    5_000: "ultra_5000",
}


class CashfreeError(RuntimeError):
    """Safe, displayable Cashfree integration error."""


def _env(*names: str, default: str = "") -> str:
    for name in names:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return default


def provider_mode() -> str:
    raw = _env(MODE_ENV_KEY, default="sandbox").lower()
    if raw in {"", "sandbox", "test", "development"}:
        return "sandbox"
    if raw in {"prod", "production", "live"}:
        return "production"
    raise CashfreeError("Cashfree mode must be sandbox or production.")


def api_configured() -> bool:
    return bool(_env(APP_ID_ENV_KEY) and _env(SECRET_KEY_ENV_KEY))


def validate_link_url(url: str) -> str:
    candidate = str(url or "").strip()
    parts = urlsplit(candidate)
    if parts.scheme != "https" or parts.hostname not in ALLOWED_LINK_HOSTS:
        raise CashfreeError("Cashfree returned an invalid payment URL.")
    return candidate


def _configured_form_url(plan: str) -> str | None:
    """Return a real hosted-form URL from env, or None when not configured."""
    key = plans.tier(plan).id
    if key not in MONTHLY_FORM_ENV_KEYS:
        return None
    configured = _env(MONTHLY_FORM_ENV_KEYS[key])
    if not configured:
        return None
    return validate_link_url(configured)


def monthly_form_url(plan: str) -> str:
    key = plans.tier(plan).id
    if key not in MONTHLY_FORM_URLS:
        raise CashfreeError("This plan does not use a Cashfree form.")
    configured = _configured_form_url(key)
    return configured or validate_link_url(MONTHLY_FORM_URLS[key])


def checkout_available(plan: str) -> bool:
    """True only when a real checkout path exists.

    API credentials create a fresh link. Otherwise the deployment must point at
    a real Cashfree form URL; the built-in placeholders are not live forms, so
    Mira refuses to send anyone to a dead checkout page.
    """
    key = plans.tier(plan).id
    if key not in MONTHLY_FORM_ENV_KEYS:
        return False
    if api_configured():
        return True
    try:
        return _configured_form_url(key) is not None
    except CashfreeError:
        return False


def _currency() -> str:
    value = _env(CURRENCY_ENV_KEY, default="INR").upper()
    if value not in {"INR", "USD"}:
        raise CashfreeError("Cashfree currency is not supported.")
    return value


def price_for(plan: str, currency: str = "INR") -> float:
    selected = plans.tier(plan)
    if selected.id == "free":
        raise CashfreeError("The Free plan does not use checkout.")
    value = selected.monthly_inr if currency == "INR" else selected.monthly_usd
    return round(float(value), 2)


def _post_json(url: str, headers: Mapping[str, str], body: Mapping[str, Any], timeout: float = 8.0) -> dict[str, Any]:
    payload = json.dumps(body, separators=(",", ":"), sort_keys=True).encode("utf-8")
    request = urlrequest.Request(url, data=payload, headers=dict(headers), method="POST")
    try:
        with urlrequest.urlopen(request, timeout=timeout) as response:
            raw = response.read()
    except urlerror.HTTPError as exc:
        if exc.code in {401, 403}:
            raise CashfreeError("Cashfree credentials are invalid.") from None
        if exc.code == 429:
            raise CashfreeError("Cashfree is rate limiting requests.") from None
        if exc.code >= 500:
            raise CashfreeError("Cashfree is temporarily unavailable.") from None
        raise CashfreeError("Cashfree rejected the checkout request.") from None
    except (urlerror.URLError, TimeoutError, OSError):
        raise CashfreeError("Cashfree could not be reached.") from None
    try:
        decoded = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise CashfreeError("Cashfree returned an invalid response.") from None
    if not isinstance(decoded, dict):
        raise CashfreeError("Cashfree returned an invalid response.")
    return decoded


def create_payment_link(plan: str, user_id: str, *, base_url: str, email: str = "") -> str:
    selected = plans.tier(plan)
    if selected.id == "free":
        raise CashfreeError("The Free plan does not use checkout.")
    if not api_configured():
        return monthly_form_url(selected.id)
    currency = _currency()
    amount = price_for(selected.id, currency)
    mode = provider_mode()
    base = SANDBOX_BASE_URL if mode == "sandbox" else PRODUCTION_BASE_URL
    user_tag = "mira_" + security.hash_value(user_id)[3:15]
    link_id = f"mira_{selected.id}_{security.new_code(8).lower()}"[:40]
    public_base = str(base_url or "").rstrip("/")
    if not public_base.startswith("https://"):
        raise CashfreeError("A public https:// base URL is required for checkout.")
    notify = public_base + "/v1/billing/webhook"
    return_url = public_base + "/console?" + urlencode({"checkout": "returned", "plan": selected.id})
    customer: dict[str, Any] = {"customer_phone": _placeholder_phone(mode)}
    if email and "@" in str(email):
        customer["customer_email"] = str(email)[:254]
    body = {
        "link_id": link_id,
        "link_amount": amount,
        "link_currency": currency,
        "link_purpose": f"Mira {selected.name} (Monthly)",
        "link_partial_payments": False,
        "customer_details": customer,
        "link_meta": {"notify_url": notify, "return_url": return_url, "upi_intent": False},
        "link_notes": {"plan": selected.id, "mira_user": user_tag, "currency": currency},
        "link_notify": {"send_sms": False, "send_email": False, "send_whatsapp": False},
    }
    headers = {
        "content-type": "application/json",
        "accept": "application/json",
        "x-client-id": _env(APP_ID_ENV_KEY),
        "x-client-secret": _env(SECRET_KEY_ENV_KEY),
        "x-api-version": _env(API_VERSION_ENV_KEY, default=DEFAULT_API_VERSION),
        "x-request-id": security.new_id("cfr"),
        "x-idempotency-key": security.sha256_hex(f"{link_id}:{user_id}")[:36],
    }
    decoded = _post_json(f"{base}/links", headers, body)
    return validate_link_url(str(decoded.get("link_url") or ""))


def _placeholder_phone(mode: str) -> str:
    configured = _env(PHONE_ENV_KEY)
    if configured:
        digits = re.sub(r"\D", "", configured)
        if 6 <= len(digits) <= 15:
            return digits
        raise CashfreeError("Cashfree placeholder phone is invalid.")
    if mode == "production":
        raise CashfreeError("Cashfree placeholder phone is required in production.")
    return "9999999999"


def checkout_url(plan: str, user_id: str, base_url: str, email: str = "") -> str:
    selected = plans.tier(plan)
    if selected.id == "free":
        return "/"
    if not checkout_available(selected.id):
        raise CashfreeError("Cashfree checkout is not configured for this plan.")
    if api_configured():
        try:
            return create_payment_link(selected.id, user_id, base_url=base_url, email=email)
        except CashfreeError:
            # The API may be enabled for the account but not yet approved for
            # payment-link creation. A configured hosted form keeps checkout
            # working without a code change once Cashfree enables the API.
            fallback = _configured_form_url(selected.id)
            if fallback:
                return fallback
            raise
    return monthly_form_url(selected.id)


# --------------------------------------------------------------------- webhooks


def webhook_secret() -> str:
    return _env(WEBHOOK_SECRET_ENV_KEY, SECRET_KEY_ENV_KEY)


def signature_ok(raw_body: bytes, timestamp: str, signature: str) -> bool:
    secret = webhook_secret()
    if not secret:
        return False
    signed = str(timestamp or "").encode("utf-8") + raw_body
    digest = base64.b64encode(hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).digest()).decode("ascii")
    return security.constant_time_eq(digest, str(signature or ""))


def _dig(payload: Mapping[str, Any], *path: str) -> Any:
    current: Any = payload
    for key in path:
        if not isinstance(current, Mapping):
            return None
        current = current.get(key)
    return current


def plan_from_amount(amount: Any, currency: str) -> str:
    try:
        value = float(amount)
    except (TypeError, ValueError):
        return ""
    table = USD_BY_AMOUNT if str(currency).upper() == "USD" else INR_BY_AMOUNT
    for price, plan in table.items():
        if abs(value - price) < 0.01:
            return plan
    return ""


def parse_webhook(payload: Mapping[str, Any]) -> dict[str, Any]:
    data = payload.get("data") if isinstance(payload.get("data"), Mapping) else {}
    event_type = str(payload.get("type") or payload.get("event_type") or "")
    order = data.get("order") if isinstance(data.get("order"), Mapping) else {}
    payment = data.get("payment") if isinstance(data.get("payment"), Mapping) else {}
    form = data.get("form") if isinstance(data.get("form"), Mapping) else {}
    customer = (
        data.get("customer_details")
        or payment.get("customer_details")
        or order.get("customer_details")
        or {}
    )
    if not isinstance(customer, Mapping):
        customer = {}
    tags = order.get("order_tags") if isinstance(order.get("order_tags"), Mapping) else {}
    notes = payment.get("payment_notes") if isinstance(payment.get("payment_notes"), Mapping) else {}
    email = str(customer.get("customer_email") or customer.get("email") or "").strip()
    plan = str(tags.get("plan") or notes.get("plan") or "").strip().lower()
    currency = str(
        payment.get("payment_currency")
        or order.get("order_currency")
        or form.get("form_currency")
        or _currency()
    ).upper()
    amount = payment.get("payment_amount") or order.get("order_amount")
    if not plan:
        plan = plan_from_amount(amount, currency)
    status = str(payment.get("payment_status") or payload.get("status") or "").upper()
    order_status = str(order.get("order_status") or "").upper()
    event_upper = event_type.upper()
    success = (
        "SUCCESS" in event_upper
        or "PAID" in event_upper
        or status in {"SUCCESS", "PAID", "COMPLETED"}
        or order_status in {"SUCCESS", "PAID", "COMPLETED"}
    )
    payment_ref = str(
        payment.get("cf_payment_id")
        or order.get("transaction_id")
        or order.get("order_id")
        or ""
    )
    event_key = str(
        payload.get("id")
        or payment_ref
        or order.get("order_id")
        or security.sha256_hex(json.dumps(payload, sort_keys=True))[:32]
    )
    return {
        "event_key": event_key[:160],
        "event_type": event_type,
        "success": success,
        "plan": plan if plan in plans.ORDER else "",
        "email": email.lower(),
        "email_hash": security.hash_email(email) if email else "",
        "currency": currency,
        "amount": float(amount) if isinstance(amount, (int, float)) else 0.0,
        "payment_ref": payment_ref[:160],
        "user_tag": str(tags.get("mira_user") or notes.get("mira_user") or ""),
    }
