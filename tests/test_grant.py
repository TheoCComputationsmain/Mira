from __future__ import annotations

import json

import pytest

from mira import grant_client


class Recorder:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, method, url, headers, body, timeout):
        self.calls.append({"method": method, "url": url, "headers": dict(headers), "body": body, "timeout": timeout})
        if not self.responses:
            raise AssertionError(f"unexpected call: {method} {url}")
        status, payload = self.responses.pop(0)
        if isinstance(payload, bytes):
            raw = payload
        else:
            raw = json.dumps(payload).encode("utf-8")
        return status, raw


def test_request_approval_posts_redacted_scope(monkeypatch):
    monkeypatch.setenv("MIRA_GRANT_BASE_URL", "https://grant.example")
    recorder = Recorder([
        (202, {
            "request_id": "gr_1",
            "status": "pending",
            "approval_url": "/approve/gr_1",
            "receipt_url": "/receipt/gr_1",
            "expires_at": "2026-12-01T10:00:00Z",
            "scope_hash": "abc123",
        }),
    ])
    result = grant_client.request_approval(
        user_id="user-1",
        task_id="task-1",
        run_id="run-1",
        idempotency_key="idem-1",
        agent="Mira",
        action="send_message",
        summary="Send a reply",
        scope={"recipient": "person@example.com", "message": "hello", "password": "secret"},
        ttl_minutes=30,
        transport=recorder,
    )
    assert result["request_id"] == "gr_1"
    assert result["approval_url"] == "https://grant.example/approve/gr_1"
    assert result["receipt_url"] == "https://grant.example/receipt/gr_1"
    assert result["scope_hash"] == "abc123"
    call = recorder.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == "https://grant.example/v1/approvals"
    assert call["headers"]["idempotency-key"] == "idem-1"
    sent = json.loads(call["body"].decode("utf-8"))
    assert sent["workspace"] == "mira"
    assert sent["action"] == "send_message"
    # Emails and secret-like keys are redacted before they leave Mira.
    assert sent["scope"]["recipient"] == "[redacted-email]"
    assert sent["scope"]["message"] == "hello"
    assert sent["scope"]["password"] != "secret"


def test_request_approval_unavailable_on_5xx(monkeypatch):
    monkeypatch.setenv("MIRA_GRANT_BASE_URL", "https://grant.example")
    recorder = Recorder([(503, b"down")])
    with pytest.raises(grant_client.GrantUnavailable):
        grant_client.request_approval(
            user_id="u",
            task_id="t",
            run_id="r",
            idempotency_key="i",
            agent="Mira",
            action="purchase",
            summary="Buy",
            transport=recorder,
        )


def test_request_approval_rejected_on_auth(monkeypatch):
    monkeypatch.setenv("MIRA_GRANT_BASE_URL", "https://grant.example")
    recorder = Recorder([(401, b"no")])
    with pytest.raises(grant_client.GrantRejected):
        grant_client.request_approval(
            user_id="u",
            task_id="t",
            run_id="r",
            idempotency_key="i",
            agent="Mira",
            action="purchase",
            summary="Buy",
            transport=recorder,
        )


def test_request_approval_missing_id_is_unavailable(monkeypatch):
    monkeypatch.setenv("MIRA_GRANT_BASE_URL", "https://grant.example")
    recorder = Recorder([(202, {"status": "pending"})])
    with pytest.raises(grant_client.GrantUnavailable):
        grant_client.request_approval(
            user_id="u",
            task_id="t",
            run_id="r",
            idempotency_key="i",
            agent="Mira",
            action="purchase",
            summary="Buy",
            transport=recorder,
        )


def test_get_approval_parses_receipt(monkeypatch):
    monkeypatch.setenv("MIRA_GRANT_BASE_URL", "https://grant.example")
    recorder = Recorder([
        (200, {
            "request_id": "gr_2",
            "status": "approved",
            "decision": "approve",
            "signed_receipt": "signed",
            "receipt_verified": True,
            "approval_url": "https://grant.example/approve/gr_2",
            "receipt": {"decision": "approve"},
        }),
    ])
    body = grant_client.get_approval("gr_2", transport=recorder)
    assert body["status"] == "approved"
    assert body["decision"] == "approve"
    assert body["signed_receipt"] == "signed"
    assert body["receipt_verified"] is True
    assert body["receipt"]["decision"] == "approve"
    assert recorder.calls[0]["url"] == "https://grant.example/v1/approvals/gr_2"


def test_decision_mapping():
    assert grant_client.decision_of({"status": "approved", "decision": "approve"}) == "approved"
    assert grant_client.decision_of({"status": "approved", "decision": "always"}) == "approved"
    assert grant_client.decision_of({"status": "approved", "decision": "auto_rule"}) == "approved"
    assert grant_client.decision_of({"status": "cancelled", "decision": "reject"}) == "rejected"
    assert grant_client.decision_of({"status": "rejected"}) == "rejected"
    assert grant_client.decision_of({"status": "expired"}) == "expired"
    assert grant_client.decision_of({"status": "pending"}) == "pending"


def test_verify_receipt_posts_signed_payload(monkeypatch):
    monkeypatch.setenv("MIRA_GRANT_BASE_URL", "https://grant.example")
    recorder = Recorder([(200, {"valid": True, "request_id": "gr_3"})])
    result = grant_client.verify_receipt("signed-body", request_id="gr_3", transport=recorder)
    assert result["valid"] is True
    call = recorder.calls[0]
    assert call["url"] == "https://grant.example/v1/receipts/verify"
    sent = json.loads(call["body"].decode("utf-8"))
    assert sent["signed_receipt"] == "signed-body"
    assert sent["request_id"] == "gr_3"


def test_only_https_urls_are_accepted_for_approval_links(monkeypatch):
    monkeypatch.setenv("MIRA_GRANT_BASE_URL", "https://grant.example")
    recorder = Recorder([
        (202, {
            "request_id": "gr_4",
            "status": "pending",
            "approval_url": "http://evil.example/approve",
        }),
    ])
    result = grant_client.request_approval(
        user_id="u",
        task_id="t",
        run_id="r",
        idempotency_key="i",
        agent="Mira",
        action="purchase",
        summary="Buy",
        transport=recorder,
    )
    assert result["approval_url"] == ""
