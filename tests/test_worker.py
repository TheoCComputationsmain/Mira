from __future__ import annotations

import json
import time

from mira import accounts, clock, db, emailer, security, tasks, worker


def _http_ok(body: str = "<html><body>same</body></html>"):
    return lambda method, url, headers, body_bytes, timeout: (200, body.encode("utf-8"))


def _grant_transport(responses):
    queue = list(responses)

    def transport(method, url, headers, body, timeout):
        if not queue:
            raise AssertionError(f"unexpected Grant call: {method} {url}")
        status, payload = queue.pop(0)
        return status, json.dumps(payload).encode("utf-8")

    return transport


def _insert_approval(task, run_id="run_test", request_id="gr_test", status="pending", action=None):
    now = clock.iso()
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO mira_approvals (
                id, user_id, task_id, run_id, grant_request_id, approval_url, receipt_url,
                status, decision, action_json, scope_hash, attempts, requested_at,
                polled_at, expires_at, decided_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', ?, '', 0, ?, NULL, ?, NULL)
            """,
            (
                security.new_id("apr"),
                task["user_id"],
                task["id"],
                run_id,
                request_id,
                f"https://grant-approve.vercel.app/approve/{request_id}",
                f"https://grant-approve.vercel.app/receipt/{request_id}",
                status,
                json.dumps(action or {"type": "send_message", "channel": "email", "text": "Hi"}, separators=(",", ":"), sort_keys=True),
                now,
                clock.plus_minutes(30),
            ),
        )
        row = conn.execute("SELECT * FROM mira_approvals WHERE grant_request_id = ?", (request_id,)).fetchone()
    return dict(row)


def test_execute_task_idempotent_for_same_slot(make_user, make_task):
    user = make_user("idem@example.com")
    task = make_task(user, payload={"url": "https://example.com/a", "label": "A"})
    transport = _http_ok("<html>baseline</html>")
    now = clock.utcnow()
    first = worker.execute_task(task, now=now, slot="slot-1", http_transport=transport)
    second = worker.execute_task(task, now=now, slot="slot-1", http_transport=transport)
    assert first["status"] == "succeeded"
    assert second["status"] == "skipped"
    assert second["reason"] == "duplicate"


def test_timeout_moves_task_to_safe_hold(make_user, make_task):
    user = make_user("timeout@example.com")
    task = make_task(user)

    def slow(*args, **kwargs):
        time.sleep(0.25)
        return 200, b"<html>late</html>"

    result = worker.execute_task(task, http_transport=slow, timeout_seconds=0.01)
    assert result["status"] == "paused_safe_hold"
    assert result["code"] == "timeout"
    refreshed = tasks.get_task(task["id"], user["id"])
    assert refreshed["status"] == "paused_safe_hold"
    assert "timed out" in refreshed["safe_hold_reason"].lower()
    # Let the abandoned worker thread finish before the next test resets the DB.
    time.sleep(0.3)


def test_external_failure_moves_to_safe_hold(make_user, make_task):
    user = make_user("external@example.com")
    task = make_task(user)

    def boom(*args, **kwargs):
        raise RuntimeError("network down")

    result = worker.execute_task(task, http_transport=boom)
    assert result["status"] == "paused_safe_hold"
    refreshed = tasks.get_task(task["id"], user["id"])
    assert refreshed["status"] == "paused_safe_hold"
    assert refreshed["consecutive_failures"] == 1


def test_circuit_breaker_blocks_scheduled_retry_until_manual_reset(make_user, make_task, monkeypatch):
    monkeypatch.setenv("MIRA_CIRCUIT_FAILURES", "2")
    monkeypatch.setenv("MIRA_CIRCUIT_COOLDOWN_MINUTES", "15")
    user = make_user("circuit@example.com")
    task = make_task(user)

    def boom(*args, **kwargs):
        return 503, b"nope"

    first = worker.execute_task(task, http_transport=boom)
    assert first["status"] == "paused_safe_hold"

    # Simulate the next scheduled attempt: the task is active again with one
    # prior failure. The second failure trips the breaker and records a cooldown.
    tasks.update_task(task["id"], status="active", consecutive_failures=1, next_run_at=clock.iso())
    second = worker.execute_task(tasks.get_task(task["id"]), http_transport=boom)
    assert second["status"] == "paused_safe_hold"
    tripped = tasks.get_task(task["id"])
    assert tripped["consecutive_failures"] == 2
    assert tripped["circuit_open_until"] is not None

    # Even if the task is active, a scheduled attempt during the cooldown is
    # refused without touching the network.
    tasks.update_task(task["id"], status="active")
    third = worker.execute_task(tasks.get_task(task["id"]), http_transport=_http_ok())
    assert third["status"] == "skipped"
    assert third["reason"] == "circuit_open"

    # A human override resumes the task, clears the breaker, and runs once.
    tasks.update_task(task["id"], status="paused_safe_hold", safe_hold_reason="Cooldown")
    fourth = worker.run_task_once(task["id"], source="manual", http_transport=_http_ok())
    assert fourth["status"] == "succeeded"


def test_quota_skip_does_not_execute(make_user, make_task):
    user = make_user("quota2@example.com")
    task = make_task(user)
    accounts.record_execution(user["id"], 7200)
    called = {"count": 0}

    def transport(*args, **kwargs):
        called["count"] += 1
        return 200, b"ok"

    result = worker.execute_task(task, http_transport=transport)
    assert result["status"] == "quota"
    assert called["count"] == 0
    refreshed = tasks.get_task(task["id"], user["id"])
    assert refreshed["next_run_at"] is not None


def test_sensitive_action_creates_grant_approval(make_user, make_task):
    user = make_user("approval@example.com")
    task = make_task(
        user,
        template_id="price_watch",
        payload={"url": "https://example.com/watch", "label": "Watch", "auto_purchase": True, "checkout_url": "https://pay.example.com/checkout"},
    )
    # first run captures baseline
    baseline = worker.execute_task(task, http_transport=_http_ok("<html>v1</html>"), slot="s1")
    assert baseline["status"] == "succeeded"
    refreshed = tasks.get_task(task["id"])
    grant = _grant_transport([
        (202, {"request_id": "gr_123", "status": "pending", "approval_url": "/approve/gr_123", "receipt_url": "/receipt/gr_123"}),
    ])
    result = worker.execute_task(
        refreshed,
        http_transport=_http_ok("<html>v2 changed</html>"),
        grant_transport=grant,
        slot="s2",
    )
    assert result["status"] == "awaiting_approval"
    assert result["approval_url"].endswith("/approve/gr_123")
    held = tasks.get_task(task["id"])
    assert held["status"] == "paused_safe_hold"
    with db.transaction() as conn:
        row = conn.execute("SELECT * FROM mira_approvals WHERE task_id = ?", (task["id"],)).fetchone()
    assert row is not None
    assert row["status"] == "pending"
    assert row["grant_request_id"] == "gr_123"


def test_grant_unavailable_safe_holds(make_user, make_task):
    user = make_user("grantdown@example.com")
    task = make_task(user, template_id="auto_reply", payload={"channel": "email", "message": "Hello there", "to": "a@example.com"})

    def grant_down(*args, **kwargs):
        raise OSError("down")

    result = worker.execute_task(task, grant_transport=grant_down, slot="s1")
    assert result["status"] == "paused_safe_hold"
    assert result["code"] == "grant_unavailable"
    refreshed = tasks.get_task(task["id"])
    assert refreshed["status"] == "paused_safe_hold"


def test_poll_approved_executes_once_and_completes_send(make_user, make_task, monkeypatch):
    user = make_user("send@example.com")
    task = make_task(user, template_id="auto_reply", payload={"channel": "email", "message": "Hello there", "to": "friend@example.com"})
    monkeypatch.setattr(emailer, "send_email", lambda *args, **kwargs: {"delivered": True, "provider": "test"})
    _insert_approval(task, request_id="gr_send", action={"type": "send_message", "channel": "email", "text": "Hello there"})
    # mark task as awaiting approval
    tasks.update_task(task["id"], status="paused_safe_hold", safe_hold_reason="Waiting for your Grant approval.")
    sent = {"count": 0}

    def http_transport(method, url, headers, body, timeout):
        sent["count"] += 1
        return 200, b"{}"

    grant = _grant_transport([
        (200, {
            "request_id": "gr_send",
            "status": "approved",
            "decision": "approve",
            "signed_receipt": "sig",
            "receipt_verified": True,
        }),
    ])
    from mira import channels
    channels.set_transport(lambda *args, **kwargs: (200, b"ok"))
    results = worker.poll_pending_approvals(grant_transport=grant, http_transport=http_transport)
    assert results and results[0]["status"] == "approved"
    refreshed = tasks.get_task(task["id"])
    assert refreshed["status"] == "completed"
    # second poll should not re-execute; approval already decided
    again = worker.poll_pending_approvals(grant_transport=_grant_transport([]))
    assert again == []


def test_poll_unverified_receipt_safe_holds(make_user, make_task):
    user = make_user("badreceipt@example.com")
    task = make_task(user, template_id="auto_reply", payload={"channel": "email", "message": "Hello", "to": "x@example.com"})
    _insert_approval(task, request_id="gr_bad", action={"type": "send_message", "channel": "email", "text": "Hello"})
    tasks.update_task(task["id"], status="paused_safe_hold", safe_hold_reason="Waiting for your Grant approval.")
    grant = _grant_transport([
        (200, {
            "request_id": "gr_bad",
            "status": "approved",
            "decision": "approve",
            "signed_receipt": "sig",
            "receipt_verified": False,
        }),
    ])
    results = worker.poll_pending_approvals(grant_transport=grant)
    assert results[0]["status"] == "uncertain"
    refreshed = tasks.get_task(task["id"])
    assert refreshed["status"] == "paused_safe_hold"
    assert "receipt" in refreshed["safe_hold_reason"].lower()


def test_recover_stuck_executing_approval_never_replays(make_user, make_task):
    user = make_user("crash@example.com")
    task = make_task(user, template_id="auto_reply", payload={"channel": "email", "message": "Hello", "to": "x@example.com"})
    row = _insert_approval(task, request_id="gr_stuck", status="executing", action={"type": "send_message", "channel": "email", "text": "Hello"})
    # make it look old
    with db.transaction() as conn:
        conn.execute("UPDATE mira_approvals SET polled_at = ? WHERE id = ?", (clock.plus_minutes(-10), row["id"]))
        conn.execute(
            "INSERT INTO mira_task_runs (id, task_id, user_id, slot, idempotency_key, status, summary, detail_json, grant_request_id, source, started_at, finished_at, duration_ms) "
            "VALUES (?, ?, ?, ?, ?, 'awaiting_approval', '', '{}', ?, 'cron', ?, NULL, 0)",
            (row["run_id"], task["id"], user["id"], clock.iso(), security.sha256_hex("k"), "gr_stuck", clock.iso()),
        )
    recovered = worker.recover_stuck_approvals()
    assert recovered == 1
    with db.transaction() as conn:
        approval = conn.execute("SELECT status FROM mira_approvals WHERE id = ?", (row["id"],)).fetchone()
        run = conn.execute("SELECT status FROM mira_task_runs WHERE id = ?", (row["run_id"],)).fetchone()
    assert approval["status"] == "uncertain"
    assert run["status"] == "paused_safe_hold"
    refreshed = tasks.get_task(task["id"])
    assert refreshed["status"] == "paused_safe_hold"
    assert "restarted" in refreshed["safe_hold_reason"].lower() or "stopped" in refreshed["safe_hold_reason"].lower()


def test_run_tick_defers_when_budget_exhausted(make_user, make_task, monkeypatch):
    user = make_user("tick@example.com")
    task = make_task(user)
    # force claim due now
    tasks.update_task(task["id"], next_run_at=clock.plus_minutes(-1))
    stats = worker.run_tick(limit=10, max_seconds=0.001)
    assert stats["claimed"] >= 1
    assert stats["deferred"] >= 1
    # task should still be due/claimable because only last_claimed_at changed
    refreshed = tasks.get_task(task["id"])
    assert refreshed["status"] == "active"
