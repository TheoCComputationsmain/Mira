from __future__ import annotations

import json

import main as app_main
from mira import accounts, clock


def test_health_and_pwa_assets(client):
    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["service"] == "mira"
    assert health.json()["ok"] is True

    manifest = client.get("/manifest.webmanifest")
    assert manifest.status_code == 200
    assert manifest.json()["short_name"] == "Mira"

    worker = client.get("/sw.js")
    assert worker.status_code == 200
    assert "mira-shell-v1" in worker.text

    icon = client.get("/icons/icon-192.svg")
    assert icon.status_code == 200
    assert icon.headers["content-type"].startswith("image/svg+xml")

    robots = client.get("/robots.txt")
    assert "Sitemap:" in robots.text
    sitemap = client.get("/sitemap.xml")
    assert "<urlset" in sitemap.text
    offline = client.get("/offline")
    assert "offline" in offline.text.lower()


def test_console_and_referrals_require_signin(client):
    console = client.get("/console", follow_redirects=False)
    assert console.status_code == 303
    assert console.headers["location"] == "/signin"
    referrals = client.get("/referrals", follow_redirects=False)
    assert referrals.status_code == 303
    assert referrals.headers["location"] == "/signin"
    assert client.get("/api/tasks").status_code == 401
    assert client.get("/api/brief").status_code == 401


def test_auth_request_and_magic_link_signin(client):
    requested = client.post(
        "/v1/auth/request",
        data={"email": "signin@example.com"},
        follow_redirects=False,
    )
    assert requested.status_code == 303
    assert requested.headers["location"] == "/signin?sent=1"
    user = accounts.get_user_by_email("signin@example.com")
    assert user is not None

    raw = accounts.create_auth_token(user["id"], "magic", ttl_minutes=30)
    verified = client.get(f"/auth/verify?token={raw}", follow_redirects=False)
    assert verified.status_code == 303
    assert verified.headers["location"] == "/console?welcome=1"
    assert app_main.SESSION_COOKIE in verified.cookies

    console = client.get("/console")
    assert console.status_code == 200
    assert "Mira" in console.text


def test_auth_rejects_invalid_email_and_bad_passcode(client, monkeypatch):
    invalid = client.post(
        "/v1/auth/request", data={"email": "not-an-email"}, follow_redirects=False
    )
    assert invalid.headers["location"] == "/signin?invalid=1"

    monkeypatch.setattr(app_main, "SIGNIN_PASSCODE", "letmein")
    bad = client.post(
        "/v1/auth/request",
        data={"email": "pass@example.com", "passcode": "wrong"},
        follow_redirects=False,
    )
    assert bad.headers["location"] == "/signin?bad=1"
    good = client.post(
        "/v1/auth/request",
        data={"email": "pass@example.com", "passcode": "letmein"},
        follow_redirects=False,
    )
    assert good.headers["location"] == "/signin?sent=1"


def test_auth_verify_rejects_used_or_invalid_token(client):
    response = client.get("/auth/verify?token=nope", follow_redirects=False)
    assert response.status_code == 400
    assert "expired" in response.text.lower()


def test_home_pricing_and_proof_card(client, make_user, sign_in):
    user = make_user("brief@example.com")
    sign_in(user)
    home = client.get("/")
    assert home.status_code == 200
    assert "Mira" in home.text

    pricing = client.get("/pricing")
    assert pricing.status_code == 200
    assert "Plus" in pricing.text and "Max" in pricing.text

    referrals = client.get("/referrals")
    assert referrals.status_code == 200

    brief = client.get("/api/brief")
    assert brief.status_code == 200
    payload = brief.json()
    assert payload["proof_code"]
    assert payload["share_url"].endswith(payload["proof_code"])

    proof = client.get(f"/proof/{payload['proof_code']}")
    assert proof.status_code == 200
    svg = client.get(f"/proof/{payload['proof_code']}.svg")
    assert svg.status_code == 200
    assert svg.headers["content-type"].startswith("image/svg+xml")


def test_create_task_json_form_and_quota(client, make_user, sign_in):
    user = make_user("creator@example.com")
    sign_in(user)
    created = client.post(
        "/api/tasks",
        json={
            "template": "bills_deadline",
            "items": [{"label": "Electricity bill", "due": "2026-12-05"}],
        },
    )
    assert created.status_code == 201
    task = created.json()["task"]
    assert task["template"] == "bills_deadline"
    assert task["status"] == "active"

    listing = client.get("/api/tasks")
    assert len(listing.json()["tasks"]) == 1

    form = client.post(
        "/api/tasks",
        data={"template": "price_watch", "url": "https://example.com/watch", "label": "Watch"},
        follow_redirects=False,
    )
    assert form.status_code == 303
    assert form.headers["location"] == "/console?created=1"

    third = client.post("/api/tasks", json={"template": "bills_deadline", "items": []})
    assert third.status_code == 201
    over = client.post("/api/tasks", json={"template": "bills_deadline", "items": []})
    assert over.status_code == 402
    assert over.json()["error"] == "payment_required"


def test_task_actions_run_pause_resume_cancel(client, make_user, sign_in):
    user = make_user("actions@example.com")
    sign_in(user)
    created = client.post(
        "/api/tasks",
        json={"template": "bills_deadline", "items": [{"label": "Rent", "due": "2026-12-20"}]},
    )
    task_id = created.json()["task"]["id"]
    headers = {"accept": "application/json"}

    run = client.post(f"/api/tasks/{task_id}/run", headers=headers)
    assert run.status_code == 200
    assert run.json()["result"]["status"] == "succeeded"

    paused = client.post(f"/api/tasks/{task_id}/pause", headers=headers)
    assert paused.json()["result"]["status"] == "paused"
    resumed = client.post(f"/api/tasks/{task_id}/resume", headers=headers)
    assert resumed.json()["result"]["status"] == "active"
    cancelled = client.post(f"/api/tasks/{task_id}/cancel", headers=headers)
    assert cancelled.json()["result"]["status"] == "cancelled"

    missing = client.post("/api/tasks/tsk_missing/pause", headers=headers)
    assert missing.status_code == 404
    unknown = client.post(f"/api/tasks/{task_id}/dance", headers=headers)
    assert unknown.status_code == 404


def test_cross_origin_and_large_payload_are_refused(client, make_user, sign_in):
    user = make_user("csrf@example.com")
    sign_in(user)
    cross = client.post(
        "/api/tasks",
        json={"template": "bills_deadline", "items": []},
        headers={"origin": "https://evil.example"},
    )
    assert cross.status_code == 403
    big = client.post(
        "/api/tasks",
        content=json.dumps({"template": "bills_deadline", "items": [], "pad": "x" * 70_000}),
        headers={"content-type": "application/json"},
    )
    assert big.status_code == 413


def test_push_subscription_validation(client, make_user, sign_in):
    user = make_user("push@example.com")
    sign_in(user)
    good = client.post(
        "/api/push/subscribe",
        json={"endpoint": "https://push.example/abc", "keys": {"p256dh": "key", "auth": "auth"}},
    )
    assert good.status_code == 200
    assert good.json()["subscribed"] is True
    bad = client.post("/api/push/subscribe", json={"endpoint": "http://nodot", "keys": {}})
    assert bad.status_code == 400


def test_cron_requires_configured_secret(client, monkeypatch):
    monkeypatch.setenv("CRON_SECRET", "s3cret")
    assert client.get("/api/cron/tick").status_code == 401
    assert client.get("/api/cron/tick", headers={"authorization": "Bearer wrong"}).status_code == 401
    tick = client.get("/api/cron/tick", headers={"authorization": "Bearer s3cret"})
    assert tick.status_code == 200
    assert tick.json()["ok"] is True
    brief = client.get("/api/cron/brief", headers={"x-cron-secret": "s3cret"})
    assert brief.status_code == 200
    assert brief.json()["ok"] is True


def test_cron_allows_local_development_without_secret(client, monkeypatch):
    monkeypatch.delenv("CRON_SECRET", raising=False)
    response = client.get("/api/cron/tick")
    assert response.status_code == 200


def test_telegram_webhook_is_idempotent(client):
    payload = {
        "update_id": 9911,
        "message": {
            "chat": {"id": 5150, "type": "private"},
            "from": {"id": 5150, "first_name": "Lin"},
            "text": "/brief",
        },
    }
    first = client.post("/webhooks/telegram", json=payload)
    assert first.status_code == 200
    assert first.json()["duplicate"] is False
    second = client.post("/webhooks/telegram", json=payload)
    assert second.json()["duplicate"] is True


def test_whatsapp_verification_and_webhook(client, monkeypatch):
    monkeypatch.setenv("MIRA_WHATSAPP_VERIFY_TOKEN", "verify-me")
    verify = client.get(
        "/webhooks/whatsapp",
        params={"hub.mode": "subscribe", "hub.verify_token": "verify-me", "hub.challenge": "abc123"},
    )
    assert verify.status_code == 200
    assert verify.text == "abc123"
    assert client.get("/webhooks/whatsapp", params={"hub.mode": "subscribe"}).status_code == 403

    payload = {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "messages": [
                                {"from": "15550001111", "id": "wamid.webhook", "text": {"body": "/brief"}}
                            ]
                        }
                    }
                ]
            }
        ]
    }
    posted = client.post("/webhooks/whatsapp", json=payload)
    assert posted.status_code == 200
    assert posted.json()["duplicate"] is False


def test_email_webhook(client):
    payload = {"from": "mailer@example.com", "subject": "Brief", "text": "/brief", "message_id": "mail-1"}
    response = client.post("/webhooks/email", json=payload)
    assert response.status_code == 200
    assert response.json()["duplicate"] is False
    again = client.post("/webhooks/email", json=payload)
    assert again.json()["duplicate"] is True


def test_billing_webhook_applies_paid_plan(client, make_user):
    user = make_user("buyer@example.com")
    payload = {
        "id": "evt_api_1",
        "type": "PAYMENT_SUCCESS_WEBHOOK",
        "data": {
            "order": {
                "order_id": "order_api_1",
                "order_amount": 299,
                "order_currency": "INR",
                "order_tags": {"plan": "plus"},
            },
            "payment": {
                "cf_payment_id": "pay_api_1",
                "payment_status": "SUCCESS",
                "payment_amount": 299,
                "payment_currency": "INR",
            },
            "customer_details": {"customer_email": "buyer@example.com"},
        },
    }
    response = client.post("/v1/billing/webhook", json=payload)
    assert response.status_code == 200
    assert response.json()["recorded"] is True
    assert response.json()["applied"] == 1
    assert accounts.get_user(user["id"])["tier"] == "plus"
    duplicate = client.post("/v1/billing/webhook", json=payload)
    assert duplicate.json()["recorded"] is False


def test_checkout_redirects_to_hosted_pages(client, make_user, sign_in, monkeypatch):
    monkeypatch.delenv("MIRA_CASHFREE_APP_ID", raising=False)
    monkeypatch.delenv("MIRA_CASHFREE_SECRET_KEY", raising=False)
    monkeypatch.delenv("MIRA_CASHFREE_PLUS_MONTHLY_URL", raising=False)
    user = make_user("checkout@example.com")
    sign_in(user)
    closed = client.get("/checkout/plus", follow_redirects=False)
    assert closed.status_code == 303
    assert closed.headers["location"] == "/pricing?billing=1"
    monkeypatch.setenv("MIRA_CASHFREE_PLUS_MONTHLY_URL", "https://payments.cashfree.com/forms/real-plus")
    paid = client.get("/checkout/plus", follow_redirects=False)
    assert paid.status_code == 303
    assert paid.headers["location"] == "https://payments.cashfree.com/forms/real-plus"
    free = client.get("/checkout/free", follow_redirects=False)
    assert free.headers["location"] == "/console"


def test_operator_billing_endpoint_history_and_claim(client, make_user, sign_in, monkeypatch):
    user = make_user("operator-api@example.com")
    sign_in(user)
    monkeypatch.setattr(app_main, "OPERATOR_SECRET", "ops-secret")
    payload = {
        "email": "operator-api@example.com",
        "plan": "plus",
        "reference": "cf_payment_9001",
        "amount": 299,
        "currency": "INR",
    }
    refused = client.post("/v1/billing/operator/record", json=payload)
    assert refused.status_code == 401

    recorded = client.post(
        "/v1/billing/operator/record",
        json=payload,
        headers={"x-mira-operator-secret": "ops-secret"},
    )
    assert recorded.status_code == 200
    assert recorded.json()["recorded"] is True
    assert recorded.json()["applied"] == 1
    assert accounts.get_user(user["id"])["tier"] == "plus"

    duplicate = client.post(
        "/v1/billing/operator/record",
        json=payload,
        headers={"x-mira-operator-secret": "ops-secret"},
    )
    assert duplicate.status_code == 200
    assert duplicate.json()["recorded"] is False
    assert duplicate.json()["duplicate"] is True

    history = client.get("/v1/billing/history")
    assert history.status_code == 200
    assert history.json()["tier"] == "plus"
    assert history.json()["history"][0]["provider"] == "operator"
    assert history.json()["history"][0]["applied"] is True
    assert history.json()["history"][0]["reference"] != "cf_payment_9001"
    assert "•" in history.json()["history"][0]["reference"]

    page = client.get("/pricing")
    assert "Billing history" in page.text
    assert "Activated" in page.text
    assert "Payment ID or Order ID" in page.text


def test_referral_redirect_sets_cookie(client):
    response = client.get("/r/ABCD1234", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/signin?ref=ABCD1234"
    assert app_main.REF_COOKIE in response.cookies
    assert response.cookies[app_main.REF_COOKIE] == "ABCD1234"


def test_logout_revokes_session(client, make_user, sign_in):
    user = make_user("logout@example.com")
    sign_in(user)
    assert client.get("/console").status_code == 200
    logout = client.post("/v1/auth/logout", follow_redirects=False)
    assert logout.status_code == 303
    assert logout.headers["location"] == "/"
    assert client.get("/console", follow_redirects=False).status_code == 303


def test_unknown_page_returns_structured_error(client):
    response = client.get("/nope")
    assert response.status_code == 404
    assert response.json()["error"] == "not_found"
