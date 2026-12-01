"""Shared fixtures. Every test runs against a fresh temporary SQLite database."""
from __future__ import annotations

import os
import pathlib
import tempfile

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="mira-tests-"))
os.environ["MIRA_DB"] = str(_TMP / "mira.db")
os.environ["MIRA_APP_ENV"] = "test"
os.environ["MIRA_ALLOW_SQLITE_IN_PROD"] = "true"
os.environ["MIRA_SESSION_SECRET"] = "mira-test-session-secret"
os.environ["MIRA_HASH_SALT"] = "mira-test-hash-salt"
os.environ["MIRA_GRANT_BASE_URL"] = "https://grant-approve.vercel.app"
for _name in (
    "DATABASE_URL",
    "NEON_DATABASE_URL",
    "MIRA_DATABASE_URL",
    "VERCEL",
    "CRON_SECRET",
    "MIRA_SIGNIN_PASSCODE",
    "MIRA_EMAIL_PROVIDER",
    "MIRA_TELEGRAM_WEBHOOK_SECRET",
    "MIRA_WHATSAPP_APP_SECRET",
    "MIRA_EMAIL_WEBHOOK_SECRET",
    "MIRA_CASHFREE_WEBHOOK_SECRET",
    "MIRA_CASHFREE_APP_ID",
    "MIRA_CASHFREE_SECRET_KEY",
    "MIRA_CIRCUIT_FAILURES",
    "MIRA_CIRCUIT_COOLDOWN_MINUTES",
    "MIRA_APPROVAL_POLL_ATTEMPTS",
):
    os.environ.pop(_name, None)

import pytest  # noqa: E402

import main as app_main  # noqa: E402
from mira import accounts, channels, clock, db, security, tasks, worker  # noqa: E402


@pytest.fixture(autouse=True)
def clean_db():
    try:
        db.SQLITE_PATH.unlink(missing_ok=True)
    except PermissionError:
        pass
    db._SCHEMA_READY = False
    db.ensure_schema()
    worker.set_http_transport(None)
    channels.set_transport(None)
    app_main._RATE.clear()
    yield


@pytest.fixture
def client():
    from fastapi.testclient import TestClient

    with TestClient(app_main.app) as test_client:
        yield test_client


@pytest.fixture
def make_user():
    def factory(email: str = "person@example.com", device: str = "device-one", verified: bool = True):
        user = accounts.create_or_get_user(email)
        if verified:
            accounts.mark_email_verified(user["id"])
        if device:
            accounts.set_device_hash(user["id"], security.hash_device(device))
        return accounts.get_user(user["id"])

    return factory


@pytest.fixture
def sign_in(client):
    def factory(user):
        raw = accounts.create_session(str(user["id"]), device_hash=str(user.get("device_hash") or ""))
        client.cookies.set(app_main.SESSION_COOKIE, raw)
        return client

    return factory


@pytest.fixture
def make_task():
    def factory(user, template_id: str = "price_watch", payload=None, **kwargs):
        if payload is None:
            payload = {"url": "https://example.com/watch", "label": "Test page"}
        return tasks.create_task(user, template_id, payload, now=clock.utcnow(), **kwargs)

    return factory
