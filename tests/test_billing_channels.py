from __future__ import annotations

import base64
import hashlib
import hmac
import json

import pytest

from mira import accounts, billing, cashfree, channels, clock, db, plans, security


def _payment_payload(email="buyer@example.com", plan="plus", amount=299, currency="INR", event_id="evt_1"):
    return {
        "id": event_id,
        "type": "PAYMENT_SUCCESS_WEBHOOK",
        "data": {
            "order": {
                "order_id": "order_1",
                "order_amount": amount,
                "order_currency": currency,
                "order_tags": {"plan": plan},
            },
            "payment": {
                "cf_payment_id": "pay_1",
                "payment_status": "SUCCESS",
                "payment_amount": amount,
                "payment_currency": currency,
            },
            "customer_details": {"customer_email": email},
        },
    }


def _payment_form_payload(email="form-buyer@example.com", amount=299, currency="INR"):
    return {
        "type": "PAYMENT_FORM_ORDER_WEBHOOK",
        "event_time": "2026-12-02T09:20:55+05:30",
        "data": {
            "form": {
                "form_id": "mira-plus-monthly",
                "cf_form_id": 2011640,
                "form_url": "https://payments.cashfree.com/forms/mira-plus-monthly",
                "form_currency": currency,
            },
            "order": {
                "order_id": "order_form_1",
                "order_amount": amount,
                "order_status": "PAID",
                "transaction_id": 1021206,
                "customer_details": {
                    "customer_email": email,
                    "customer_phone": "9999999999",
                    "customer_name": "Form Buyer",
                },
                "amount_details": [
                    {"title": "Mira Plus Monthly", "value": amount, "quantity": 1}
                ],
            },
        },
    }


def test_cashfree_parse_payment_form_webhook_and_apply(make_user):
    parsed = cashfree.parse_webhook(_payment_form_payload())
    assert parsed["success"] is True
    assert parsed["plan"] == "plus"
    assert parsed["email"] == "form-buyer@example.com"
    assert parsed["email_hash"] == security.hash_email("form-buyer@example.com")
    assert parsed["amount"] == 299.0
    assert parsed["currency"] == "INR"
    assert parsed["payment_ref"] == "1021206"

    user = make_user("form-buyer@example.com")
    first = billing.record_event(parsed)
    assert first["recorded"] is True
    assert len(first["applied"]) == 1
    assert first["applied"][0]["plan"] == "plus"
    assert accounts.get_user(user["id"])["tier"] == "plus"


def test_cashfree_parse_webhook_and_plan_from_amount():
    parsed = cashfree.parse_webhook(_payment_payload())
    assert parsed["success"] is True
    assert parsed["plan"] == "plus"
    assert parsed["email"] == "buyer@example.com"
    assert parsed["email_hash"] == security.hash_email("buyer@example.com")
    assert parsed["amount"] == 299.0
    assert parsed["payment_ref"] == "pay_1"

    inferred = cashfree.parse_webhook(
        {
            "type": "PAYMENT_SUCCESS_WEBHOOK",
            "data": {
                "order": {"order_id": "o2", "order_amount": 3499, "order_currency": "INR"},
                "payment": {"cf_payment_id": "p2", "payment_status": "SUCCESS", "payment_amount": 3499, "payment_currency": "INR"},
            },
        }
    )
    assert inferred["plan"] == "max"


def test_cashfree_webhook_signature_round_trip(monkeypatch):
    monkeypatch.setenv("MIRA_CASHFREE_WEBHOOK_SECRET", "webhook-secret")
    raw = b'{"hello":"world"}'
    timestamp = "1710000000"
    digest = base64.b64encode(
        hmac.new(b"webhook-secret", timestamp.encode() + raw, hashlib.sha256).digest()
    ).decode()
    assert cashfree.signature_ok(raw, timestamp, digest) is True
    assert cashfree.signature_ok(raw, timestamp, "wrong") is False
    assert cashfree.signature_ok(raw, "1", digest) is False


def test_checkout_url_falls_back_to_hosted_form(monkeypatch):
    monkeypatch.delenv("MIRA_CASHFREE_APP_ID", raising=False)
    monkeypatch.delenv("MIRA_CASHFREE_SECRET_KEY", raising=False)
    monkeypatch.delenv("MIRA_CASHFREE_PLUS_MONTHLY_URL", raising=False)
    assert cashfree.checkout_url("free", "u", "https://mira.test") == "/"
    # The built-in form slugs are placeholders, so checkout stays closed until a
    # real Cashfree form URL or API credentials are configured.
    assert cashfree.checkout_available("plus") is False
    try:
        cashfree.checkout_url("plus", "u", "https://mira.test")
    except cashfree.CashfreeError:
        pass
    else:
        raise AssertionError("unconfigured checkout must not redirect to a dead form")
    monkeypatch.setenv("MIRA_CASHFREE_PLUS_MONTHLY_URL", "https://payments.cashfree.com/forms/real-plus")
    assert cashfree.checkout_available("plus") is True
    assert cashfree.checkout_url("plus", "u", "https://mira.test").endswith("/real-plus")
    assert cashfree.price_for("pro", "INR") == 999
    assert cashfree.price_for("max", "USD") == 149


def test_checkout_uses_hosted_form_when_api_link_creation_fails(monkeypatch):
    monkeypatch.setenv("MIRA_CASHFREE_APP_ID", "app-id")
    monkeypatch.setenv("MIRA_CASHFREE_SECRET_KEY", "secret-key")
    monkeypatch.setenv(
        "MIRA_CASHFREE_PLUS_MONTHLY_URL",
        "https://payments.cashfree.com/forms/mira-plus-monthly",
    )

    def fail(*args, **kwargs):
        raise cashfree.CashfreeError("link_creation_api is not enabled or approved")

    monkeypatch.setattr(cashfree, "create_payment_link", fail)
    assert cashfree.checkout_available("plus") is True
    assert (
        cashfree.checkout_url("plus", "u", "https://mira.test")
        == "https://payments.cashfree.com/forms/mira-plus-monthly"
    )


def test_hosted_form_env_keys_map_to_all_paid_plans(monkeypatch):
    monkeypatch.delenv("MIRA_CASHFREE_APP_ID", raising=False)
    monkeypatch.delenv("MIRA_CASHFREE_SECRET_KEY", raising=False)
    urls = {
        "plus": "https://payments.cashfree.com/forms/mira-plus-monthly",
        "pro": "https://payments.cashfree.com/forms/mira-pro-monthly",
        "max": "https://payments.cashfree.com/forms/mira-max-monthly",
    }
    for plan, url in urls.items():
        monkeypatch.setenv(cashfree.MONTHLY_FORM_ENV_KEYS[plan], url)
        assert cashfree.checkout_available(plan) is True
        assert cashfree.checkout_url(plan, "u", "https://mira.test") == url


def test_billing_event_applies_plan_once(make_user):
    user = make_user("buyer@example.com")
    parsed = cashfree.parse_webhook(_payment_payload())
    first = billing.record_event(parsed)
    assert first["recorded"] is True
    assert len(first["applied"]) == 1
    assert first["applied"][0]["plan"] == "plus"
    refreshed = accounts.get_user(user["id"])
    assert refreshed["tier"] == "plus"
    expiry = clock.parse(refreshed["tier_expires_at"])
    assert expiry and expiry > clock.as_utc()

    duplicate = billing.record_event(parsed)
    assert duplicate["recorded"] is False
    assert duplicate["reason"] == "duplicate"
    still = accounts.get_user(user["id"])
    assert still["tier_expires_at"] == refreshed["tier_expires_at"]


def test_billing_claims_payment_recorded_before_signup():
    parsed = cashfree.parse_webhook(_payment_payload(email="later@example.com", event_id="evt_later"))
    recorded = billing.record_event(parsed)
    assert recorded["recorded"] is True
    assert recorded["applied"] == []

    user = accounts.create_or_get_user("later@example.com")
    applied = billing.claim_for_user(accounts.get_user(user["id"]))
    assert len(applied) == 1
    assert accounts.get_user(user["id"])["tier"] == "plus"
    # A second claim does not extend the same payment again.
    assert billing.claim_for_user(accounts.get_user(user["id"])) == []


def test_billing_claim_by_cashfree_payment_reference():
    parsed = cashfree.parse_webhook(
        _payment_payload(email="mistyped@example.com", event_id="evt_reference_only")
    )
    assert parsed["event_key"] == "evt_reference_only"
    assert parsed["payment_ref"] == "pay_1"
    recorded = billing.record_event(parsed)
    assert recorded["recorded"] is True
    assert recorded["applied"] == []

    user = accounts.create_or_get_user("mistyped@example.com")
    # The customer pasted the Cashfree Payment ID, not the webhook event key.
    applied = billing.claim_reference(accounts.get_user(user["id"]), "pay_1")
    assert len(applied) == 1
    assert accounts.get_user(user["id"])["tier"] == "plus"
    assert billing.claim_reference(accounts.get_user(user["id"]), "pay_1") == []


def test_operator_payment_is_idempotent_and_activates_account():
    user = accounts.create_or_get_user("operator-buyer@example.com")
    first = billing.record_operator_payment(
        "operator-buyer@example.com", "pro", "cf_order_9001", amount=999, currency="INR"
    )
    assert first["recorded"] is True
    assert first["provider"] == "operator"
    assert len(first["applied"]) == 1
    assert accounts.get_user(user["id"])["tier"] == "pro"
    expiry = accounts.get_user(user["id"])["tier_expires_at"]

    duplicate = billing.record_operator_payment(
        "operator-buyer@example.com", "pro", "cf_order_9001", amount=999, currency="INR"
    )
    assert duplicate["recorded"] is False
    assert duplicate["reason"] == "duplicate"
    assert accounts.get_user(user["id"])["tier_expires_at"] == expiry
    assert billing.mask_reference("cf_order_9001").endswith("9001")


def test_operator_payment_rejects_bad_input():
    assert billing.record_operator_payment("", "plus", "ref")["reason"] == "invalid_email"
    assert billing.record_operator_payment("a@example.com", "free", "ref")["reason"] == "invalid_plan"
    assert billing.record_operator_payment("a@example.com", "plus", " ")["reason"] == "missing_reference"


def test_billing_rejects_unknown_plan_and_missing_event_id():
    assert billing.record_event({"event_key": "", "success": True, "plan": "plus"})["recorded"] is False
    result = billing.record_event({"event_key": "e1", "success": True, "plan": "platinum"})
    assert result["recorded"] is True
    assert result["success"] is False
    assert result["applied"] == []


def test_telegram_parser_and_idempotent_inbound():
    payload = {
        "update_id": 12345,
        "message": {
            "chat": {"id": 999, "type": "private"},
            "from": {"id": 999, "first_name": "Ada"},
            "text": "/brief",
        },
    }
    parsed = channels.parse_telegram(payload)
    assert parsed is not None
    assert parsed["channel"] == "telegram"
    assert parsed["external_id"] == "999"
    assert parsed["event_key"] == "12345"
    assert parsed["display_name"] == "Ada"

    first = channels.handle_inbound(parsed)
    assert first["duplicate"] is False
    assert "While you slept" in first["reply"]
    second = channels.handle_inbound(parsed)
    assert second["duplicate"] is True


def test_whatsapp_parser():
    payload = {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "messaging_product": "whatsapp",
                            "contacts": [{"profile": {"name": "Grace"}}],
                            "messages": [
                                {"from": "15551234567", "id": "wamid.1", "text": {"body": "hello"}}
                            ],
                        }
                    }
                ]
            }
        ]
    }
    parsed = channels.parse_whatsapp(payload)
    assert parsed is not None
    assert parsed["channel"] == "whatsapp"
    assert parsed["external_id"] == "15551234567"
    assert parsed["event_key"] == "wamid.1"
    assert parsed["display_name"] == "Grace"
    assert channels.parse_whatsapp({}) is None


def test_email_parser():
    parsed = channels.parse_email(
        {
            "from": "Person <Person@Example.com>",
            "subject": "Hello",
            "text": "Body",
            "message_id": "mail-1",
        }
    )
    assert parsed is not None
    assert parsed["email"] == "person@example.com"
    assert parsed["event_key"] == "mail-1"
    assert "Hello" in parsed["text"]
    assert channels.parse_email({"from": "not-an-email"}) is None


def test_channel_signatures(monkeypatch):
    monkeypatch.setenv("MIRA_TELEGRAM_WEBHOOK_SECRET", "tg-secret")
    assert channels.telegram_authorized({"x-telegram-bot-api-secret-token": "tg-secret"}) is True
    assert channels.telegram_authorized({"x-telegram-bot-api-secret-token": "wrong"}) is False

    monkeypatch.setenv("MIRA_WHATSAPP_APP_SECRET", "wa-secret")
    raw = b'{"entry":[]}'
    digest = hmac.new(b"wa-secret", raw, hashlib.sha256).hexdigest()
    assert channels.whatsapp_signature_ok(raw, "sha256=" + digest) is True
    assert channels.whatsapp_signature_ok(raw, "sha256=bad") is False

    monkeypatch.setenv("MIRA_EMAIL_WEBHOOK_SECRET", "email-secret")
    encoded = base64.b64encode(
        hmac.new(b"email-secret", raw, hashlib.sha256).digest()
    ).decode()
    assert channels.email_authorized({"x-mira-signature": encoded}, raw) is True
    assert channels.email_authorized({"x-mira-signature": "sha256=" + encoded}, raw) is True
    assert channels.email_authorized({"x-mira-signature": "bad"}, raw) is False


def test_telegram_send_reply_uses_injected_transport(monkeypatch):
    monkeypatch.setenv("MIRA_TELEGRAM_BOT_TOKEN", "token")
    calls = []

    def transport(method, url, headers, body, timeout):
        calls.append((method, url, json.loads(body.decode("utf-8"))))
        return 200, b"{}"

    channels.set_transport(transport)
    result = channels.send_reply("telegram", "42", "hello there")
    assert result["delivered"] is True
    assert calls[0][0] == "POST"
    assert calls[0][1].endswith("/sendMessage")
    assert calls[0][2]["chat_id"] == "42"
    assert calls[0][2]["text"] == "hello there"


def test_unconfigured_channel_reports_cleanly(monkeypatch):
    monkeypatch.delenv("MIRA_TELEGRAM_BOT_TOKEN", raising=False)
    result = channels.send_reply("telegram", "42", "hello")
    assert result["delivered"] is False
    assert result["reason"] == "not_configured"


def test_pricing_page_contract():
    tiers = {item["tier"]: item for item in plans.all_plans()}
    assert tiers["free"]["daily_execution_seconds"] == 7200
    assert tiers["plus"]["max_active_tasks"] == 15
    assert tiers["pro"]["concurrent_workers"] == 3
    assert tiers["max"]["api_access"] is True
    assert tiers["max"]["grant_escrow"] is True
    assert plans.schedule_note("pro") == "Every 15 minutes, 24/7"
