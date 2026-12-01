"""Mira's device-off execution engine.

Every run is bounded, deduplicated, and reversible. A network timeout, malformed
response, unverified Grant receipt, or unexpected exception moves the task into
``paused_safe_hold``. Mira never guesses and never performs a sensitive action
twice: a run slot has one idempotency key, and an approval is claimed atomically
before the deferred action executes.
"""
from __future__ import annotations

import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Callable, Mapping
from urllib import error as urlerror
from urllib import request as urlrequest

from . import accounts, channels, clock, db, grant_client, push, referrals, security, tasks

HttpTransport = Callable[[str, str, Mapping[str, str], bytes | None, float], tuple[int, bytes]]

MAX_BODY_BYTES = 512 * 1024
_HTTP_TRANSPORT: HttpTransport | None = None


class ExecutionError(RuntimeError):
    def __init__(self, message: str, code: str = "execution_error") -> None:
        super().__init__(message)
        self.code = code


class ExternalServiceError(ExecutionError):
    """A third-party API failed, timed out, or answered ambiguously."""


class UncertaintyError(ExecutionError):
    """The result cannot be known without risking a double action."""


class TaskTimeout(ExecutionError):
    pass


@dataclass
class Outcome:
    status: str
    summary: str
    detail: dict[str, Any] = field(default_factory=dict)
    approval: dict[str, Any] | None = None


def set_http_transport(transport: HttpTransport | None) -> None:
    global _HTTP_TRANSPORT
    _HTTP_TRANSPORT = transport


def _timeout_seconds() -> float:
    try:
        return max(1.0, min(25.0, float(os.environ.get("MIRA_TASK_TIMEOUT_SECONDS", "8"))))
    except (TypeError, ValueError):
        return 8.0


def _circuit_threshold() -> int:
    try:
        return max(1, min(20, int(os.environ.get("MIRA_CIRCUIT_FAILURES", "3"))))
    except (TypeError, ValueError):
        return 3


def _circuit_cooldown_minutes() -> int:
    try:
        return max(1, min(1440, int(os.environ.get("MIRA_CIRCUIT_COOLDOWN_MINUTES", "15"))))
    except (TypeError, ValueError):
        return 15


def _poll_max_attempts() -> int:
    try:
        return max(1, min(60, int(os.environ.get("MIRA_APPROVAL_POLL_ATTEMPTS", "6"))))
    except (TypeError, ValueError):
        return 6


# --------------------------------------------------------------------- transport


def _default_transport(
    method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float
) -> tuple[int, bytes]:
    request = urlrequest.Request(url, data=body, headers=dict(headers), method=method)
    try:
        with urlrequest.urlopen(request, timeout=timeout) as response:
            status = int(getattr(response, "status", 0) or response.getcode())
            return status, response.read(MAX_BODY_BYTES)
    except urlerror.HTTPError as exc:
        try:
            payload = exc.read(MAX_BODY_BYTES)
        except Exception:
            payload = b""
        return int(getattr(exc, "code", 0) or 0), payload
    except (urlerror.URLError, TimeoutError, OSError) as exc:
        raise ExternalServiceError("The remote service could not be reached.", "unreachable") from exc


def _http(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    body: Mapping[str, Any] | None = None,
    transport: HttpTransport | None = None,
    deadline: float | None = None,
) -> tuple[int, bytes]:
    if not str(url).startswith("https://"):
        raise ExecutionError("Only secure https:// endpoints are allowed.", "insecure_url")
    merged = {
        "accept": "text/html,application/json;q=0.9,*/*;q=0.8",
        "user-agent": "Mira/1.0 (device-off worker)",
    }
    if headers:
        merged.update({str(key): str(value) for key, value in headers.items()})
    payload = json.dumps(body, separators=(",", ":"), sort_keys=True).encode("utf-8") if body is not None else None
    timeout = 5.0
    if deadline is not None:
        timeout = max(0.2, min(timeout, deadline - time.monotonic()))
    caller = transport or _HTTP_TRANSPORT or _default_transport
    try:
        status, raw = caller(method, url, merged, payload, timeout)
    except ExternalServiceError:
        raise
    except Exception as exc:
        raise ExternalServiceError("The remote service could not be reached.", "unreachable") from exc
    if status >= 500:
        raise ExternalServiceError(f"The remote service failed (HTTP {status}).", "remote_5xx")
    if status in {401, 403, 429}:
        raise ExternalServiceError(f"The remote service refused access (HTTP {status}).", "remote_denied")
    if status == 0:
        raise ExternalServiceError("The remote service did not answer.", "no_response")
    return status, raw


def _bounded(fn: Callable[[], Outcome], seconds: float) -> Outcome:
    executor = ThreadPoolExecutor(max_workers=1)
    future = executor.submit(fn)
    try:
        return future.result(timeout=max(0.1, seconds))
    except FutureTimeout as exc:
        future.cancel()
        raise TaskTimeout("The task exceeded its hard time limit.", "timeout") from exc
    finally:
        executor.shutdown(wait=False, cancel_futures=True)


# --------------------------------------------------------------------- executors


def _normalize_text(raw: bytes) -> str:
    text = raw.decode("utf-8", "replace")
    return re.sub(r"\s+", " ", text).strip()[:400_000]


def _execute_price_watch(
    task: dict[str, Any], user: dict[str, Any], deadline: float, transport: HttpTransport | None
) -> Outcome:
    payload = task.get("payload") or {}
    url = str(payload.get("url") or "")
    label = str(payload.get("label") or "Watched page")[:120]
    status, raw = _http("GET", url, transport=transport, deadline=deadline)
    if status not in {200, 203, 204, 206}:
        raise ExternalServiceError(f"The watched page answered HTTP {status}.", "unexpected_status")
    normalized = _normalize_text(raw)
    if not normalized:
        raise UncertaintyError("The watched page returned an empty body.", "empty_body")
    digest = security.sha256_hex(normalized)
    memory_key = f"watch:{task['id']}"
    previous = tasks.memory_get(str(user["id"]), "watch", memory_key)
    snapshot = json.dumps({"hash": digest, "label": label, "at": clock.iso()}, separators=(",", ":"))
    if previous is None:
        tasks.memory_set(str(user["id"]), "watch", memory_key, snapshot)
        return Outcome("succeeded", f"Baseline captured for {label}.", {"label": label, "changed": False})
    previous_hash = str(previous.get("content_hash") or "")
    previous_payload = security.safe_json_loads(previous.get("content"), {}) or {}
    changed = bool(previous_payload.get("hash") and previous_payload.get("hash") != digest)
    tasks.memory_set(str(user["id"]), "watch", memory_key, snapshot)
    detail = {
        "label": label,
        "url": security.scrub_text(url, limit=300),
        "changed": changed,
        "previous_hash": previous_hash[:16],
        "current_hash": digest[:16],
    }
    if not changed:
        return Outcome("succeeded", f"No change on {label}.", detail)
    if bool(payload.get("auto_purchase")):
        return Outcome(
            "approval_required",
            f"{label} changed. Mira can complete the purchase after Grant approval.",
            detail,
            {
                "agent": "Mira",
                "action": "purchase",
                "summary": f"Purchase after a verified change on {label}.",
                "scope": {
                    "label": label,
                    "page": url,
                    "checkout": str(payload.get("checkout_url") or ""),
                    "current_hash": digest[:24],
                },
                "action_json": {
                    "type": "purchase",
                    "checkout_url": str(payload.get("checkout_url") or ""),
                    "label": label,
                },
            },
        )
    return Outcome("succeeded", f"{label} changed. Open Mira to review it.", detail)


def _resolve_recipient(user_id: str, channel: str) -> str:
    channel = str(channel or "").strip().lower()
    with db.transaction() as conn:
        row = conn.execute(
            "SELECT channel_ref FROM mira_channel_links WHERE user_id = ? AND channel = ? "
            "ORDER BY created_at DESC LIMIT 1",
            (user_id, channel),
        ).fetchone()
    if row and row["channel_ref"]:
        return str(row["channel_ref"])
    if channel == "email":
        user = accounts.get_user(user_id) or {}
        if user.get("email"):
            return str(user["email"])
    raise ExecutionError("No reply address is linked for this channel.", "no_recipient")


def _execute_auto_reply(
    task: dict[str, Any], user: dict[str, Any], deadline: float, transport: HttpTransport | None
) -> Outcome:
    payload = task.get("payload") or {}
    channel = str(payload.get("channel") or "email")
    text = security.scrub_text(payload.get("message") or "", limit=1200)
    if len(text) < 3:
        raise ExecutionError("The reply is empty.", "empty_reply")
    recipient = _resolve_recipient(str(user["id"]), channel)
    if not recipient:
        raise ExecutionError("No reply address is linked for this channel.", "no_recipient")
    return Outcome(
        "approval_required",
        f"Drafted a {channel} reply. Waiting for your Grant approval.",
        {"channel": channel, "recipient_hash": security.hash_value(recipient)[:18], "length": len(text)},
        {
            "agent": "Mira",
            "action": "send_message",
            "summary": f"Send a {channel} reply on your behalf.",
            "scope": {
                "channel": channel,
                "recipient": recipient,
                "message": text,
            },
            "action_json": {"type": "send_message", "channel": channel, "text": text},
        },
    )


def _execute_bills(task: dict[str, Any], user: dict[str, Any], deadline: float, transport: HttpTransport | None) -> Outcome:
    payload = task.get("payload") or {}
    items = payload.get("items") if isinstance(payload.get("items"), list) else []
    today = clock.as_utc().date()
    upcoming: list[dict[str, Any]] = []
    overdue: list[dict[str, Any]] = []
    for item in items[:50]:
        if not isinstance(item, dict):
            continue
        label = str(item.get("label") or "Deadline")[:120]
        try:
            due = date.fromisoformat(str(item.get("due") or ""))
        except ValueError:
            continue
        days = (due - today).days
        entry = {"label": label, "due": due.isoformat(), "days": days}
        if days < 0:
            overdue.append(entry)
        elif days <= 7:
            upcoming.append(entry)
    upcoming.sort(key=lambda item: item["due"])
    overdue.sort(key=lambda item: item["due"])
    if not items:
        summary = "No bills or deadlines configured yet."
    elif overdue:
        summary = f"{len(overdue)} item(s) overdue and {len(upcoming)} due this week."
    elif upcoming:
        first = upcoming[0]
        summary = f"{len(upcoming)} item(s) due this week. Next: {first['label']} on {first['due']}."
    else:
        summary = "Nothing is due in the next seven days."
    return Outcome("succeeded", summary, {"upcoming": upcoming, "overdue": overdue})


def _execute_plan(
    task: dict[str, Any], user: dict[str, Any], deadline: float, transport: HttpTransport | None
) -> Outcome:
    template = str(task.get("template") or "price_watch")
    if template == "price_watch":
        return _execute_price_watch(task, user, deadline, transport)
    if template == "auto_reply":
        return _execute_auto_reply(task, user, deadline, transport)
    if template == "bills_deadline":
        return _execute_bills(task, user, deadline, transport)
    raise ExecutionError("Unknown task template.", "unknown_template")


# ---------------------------------------------------------------- persistence


def _create_run(
    task: dict[str, Any], *, run_id: str, slot: str, idempotency_key: str, source: str, now
) -> bool:
    with db.transaction() as conn:
        inserted = conn.execute(
            "INSERT OR IGNORE INTO mira_task_runs "
            "(id, task_id, user_id, slot, idempotency_key, status, summary, detail_json, "
            "grant_request_id, source, started_at, finished_at, duration_ms) "
            "VALUES (?, ?, ?, ?, ?, 'running', '', '{}', NULL, ?, ?, NULL, 0)",
            (
                run_id,
                task["id"],
                task["user_id"],
                slot,
                idempotency_key,
                source,
                clock.iso(now),
            ),
        )
        return inserted.rowcount == 1


def _finish_run(
    run_id: str,
    status: str,
    summary: str,
    detail: Mapping[str, Any] | None = None,
    *,
    grant_request_id: str | None = None,
    duration_ms: int = 0,
    now=None,
) -> None:
    payload = security.scrub_text(json.dumps(security.redact_scope(detail or {}), separators=(",", ":")), limit=6000)
    with db.transaction() as conn:
        conn.execute(
            "UPDATE mira_task_runs SET status = ?, summary = ?, detail_json = ?, "
            "grant_request_id = COALESCE(?, grant_request_id), finished_at = ?, duration_ms = ? WHERE id = ?",
            (
                str(status)[:40],
                security.scrub_text(summary, limit=500),
                payload,
                grant_request_id,
                clock.iso(now),
                max(0, int(duration_ms)),
                run_id,
            ),
        )


def _safe_hold(
    task: dict[str, Any],
    run_id: str,
    *,
    reason: str,
    summary: str,
    code: str,
    now,
    duration_ms: int = 0,
) -> dict[str, Any]:
    failures = int(task.get("consecutive_failures") or 0) + 1
    circuit_until = (
        clock.plus_minutes(_circuit_cooldown_minutes(), now) if failures >= _circuit_threshold() else None
    )
    tasks.update_task(
        task["id"],
        status="paused_safe_hold",
        safe_hold_reason=reason,
        next_run_at=None,
        consecutive_failures=failures,
        circuit_open_until=circuit_until,
    )
    _finish_run(
        run_id,
        "paused_safe_hold",
        summary,
        {"reason": reason, "code": code},
        duration_ms=duration_ms,
        now=now,
    )
    push.notify(
        str(task["user_id"]),
        "safe_hold",
        "Mira paused safely",
        f"{reason} Nothing was guessed or repeated.",
        "/console#safe-hold",
        now=now,
    )
    accounts.audit(str(task["user_id"]), "task.safe_hold", {"task": task["id"], "code": code})
    return {
        "status": "paused_safe_hold",
        "task_id": task["id"],
        "reason": reason,
        "code": code,
        "summary": summary,
    }


def _save_approval(
    approval: Mapping[str, Any],
    *,
    user_id: str,
    task_id: str,
    run_id: str,
    action_json: Mapping[str, Any],
    scope_hash: str,
    requested_at: str,
) -> str:
    approval_id = security.new_id("apr")
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO mira_approvals (
                id, user_id, task_id, run_id, grant_request_id, approval_url, receipt_url,
                status, decision, action_json, scope_hash, attempts, requested_at,
                polled_at, expires_at, decided_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', '', ?, ?, 0, ?, NULL, ?, NULL)
            """,
            (
                approval_id,
                user_id,
                task_id,
                run_id,
                str(approval.get("request_id") or ""),
                str(approval.get("approval_url") or ""),
                str(approval.get("receipt_url") or ""),
                json.dumps(action_json, separators=(",", ":"), sort_keys=True),
                str(scope_hash or approval.get("scope_hash") or "")[:120],
                requested_at,
                str(approval.get("expires_at") or "") or None,
            ),
        )
        row = conn.execute(
            "SELECT id FROM mira_approvals WHERE grant_request_id = ?",
            (str(approval.get("request_id") or ""),),
        ).fetchone()
    return str(row["id"]) if row else approval_id


# ------------------------------------------------------------------- public API


def execute_task(
    task: dict[str, Any],
    *,
    source: str = "cron",
    now=None,
    slot: str | None = None,
    grant_transport: grant_client.Transport | None = None,
    http_transport: HttpTransport | None = None,
    timeout_seconds: float | None = None,
) -> dict[str, Any]:
    now = now or clock.utcnow()
    fresh = tasks.get_task(str(task.get("id") or ""))
    if not fresh:
        return {"status": "skipped", "reason": "missing"}
    task = fresh
    if str(task.get("status")) != "active":
        return {"status": "skipped", "reason": "not_active", "task_id": task["id"]}
    user = accounts.refresh_tier(accounts.get_user(str(task["user_id"])), now)
    if not user:
        return {"status": "skipped", "reason": "missing_user", "task_id": task["id"]}

    circuit_until = clock.parse(task.get("circuit_open_until"))
    if circuit_until and circuit_until > clock.as_utc(now):
        return {
            "status": "skipped",
            "reason": "circuit_open",
            "task_id": task["id"],
            "resume_at": clock.iso(circuit_until),
        }

    run_slot = slot or str(task.get("next_run_at") or clock.iso(now))
    idempotency_key = security.sha256_hex(f"mira-run:{task['id']}:{run_slot}")[:64]
    run_id = security.new_id("run")
    if not _create_run(task, run_id=run_id, slot=run_slot, idempotency_key=idempotency_key, source=source, now=now):
        return {"status": "skipped", "reason": "duplicate", "task_id": task["id"]}

    quota = accounts.quota_for(user, now)
    if not quota["allowed"]:
        _finish_run(
            run_id,
            "skipped_quota",
            quota["reason"] or "No execution budget remaining.",
            {"quota": quota},
            now=now,
        )
        tasks.update_task(
            task["id"],
            next_run_at=clock.next_utc_midnight(now),
            last_run_at=clock.iso(now),
            updated_at=clock.iso(now),
        )
        push.notify(
            str(task["user_id"]),
            "quota",
            "Today's free window is complete",
            "Mira will resume at the next daily window. Upgrade to Plus for 24/7 work.",
            "/pricing",
            now=now,
        )
        return {"status": "quota", "task_id": task["id"], "run_id": run_id, "reason": quota["reason"]}

    seconds = timeout_seconds if timeout_seconds is not None else _timeout_seconds()
    deadline = time.monotonic() + max(0.2, seconds)
    started = time.monotonic()
    try:
        outcome = _bounded(lambda: _execute_plan(task, user, deadline, http_transport), seconds)
    except TaskTimeout as exc:
        duration = int((time.monotonic() - started) * 1000)
        accounts.record_execution(str(task["user_id"]), time.monotonic() - started, now)
        return _safe_hold(
            task,
            run_id,
            reason="The task timed out. Mira stopped instead of guessing.",
            summary=str(exc),
            code="timeout",
            now=now,
            duration_ms=duration,
        )
    except ExternalServiceError as exc:
        duration = int((time.monotonic() - started) * 1000)
        accounts.record_execution(str(task["user_id"]), time.monotonic() - started, now)
        return _safe_hold(
            task,
            run_id,
            reason="An external service failed. Mira stopped safely.",
            summary=str(exc),
            code=exc.code,
            now=now,
            duration_ms=duration,
        )
    except (UncertaintyError, ExecutionError) as exc:
        duration = int((time.monotonic() - started) * 1000)
        accounts.record_execution(str(task["user_id"]), time.monotonic() - started, now)
        return _safe_hold(
            task,
            run_id,
            reason=str(exc) or "Mira could not verify the result.",
            summary=str(exc),
            code=getattr(exc, "code", "uncertain"),
            now=now,
            duration_ms=duration,
        )
    except Exception:
        duration = int((time.monotonic() - started) * 1000)
        accounts.record_execution(str(task["user_id"]), time.monotonic() - started, now)
        return _safe_hold(
            task,
            run_id,
            reason="Mira hit an unexpected error and stopped safely.",
            summary="Unexpected execution error.",
            code="internal_error",
            now=now,
            duration_ms=duration,
        )

    duration = int((time.monotonic() - started) * 1000)
    duration_seconds = max(0.001, time.monotonic() - started)
    accounts.record_execution(str(task["user_id"]), duration_seconds, now)

    if outcome.status == "approval_required" and outcome.approval:
        plan = outcome.approval
        try:
            approval = grant_client.request_approval(
                user_id=str(task["user_id"]),
                task_id=str(task["id"]),
                run_id=run_id,
                idempotency_key=f"mira-{run_id}",
                agent=str(plan.get("agent") or "Mira"),
                action=str(plan.get("action") or "sensitive_action"),
                summary=str(plan.get("summary") or outcome.summary),
                scope=plan.get("scope") or {},
                ttl_minutes=30,
                transport=grant_transport,
            )
        except grant_client.GrantUnavailable as exc:
            return _safe_hold(
                task,
                run_id,
                reason="Grant could not be reached, so nothing sensitive was sent.",
                summary=str(exc),
                code="grant_unavailable",
                now=now,
                duration_ms=duration,
            )
        except grant_client.GrantRejected as exc:
            return _safe_hold(
                task,
                run_id,
                reason="Grant rejected the approval request, so Mira stopped.",
                summary=str(exc),
                code="grant_rejected",
                now=now,
                duration_ms=duration,
            )
        approval_id = _save_approval(
            approval,
            user_id=str(task["user_id"]),
            task_id=str(task["id"]),
            run_id=run_id,
            action_json=plan.get("action_json") or {},
            scope_hash=str(approval.get("scope_hash") or ""),
            requested_at=clock.iso(now),
        )
        _finish_run(
            run_id,
            "awaiting_approval",
            outcome.summary,
            outcome.detail,
            grant_request_id=str(approval.get("request_id") or ""),
            duration_ms=duration,
            now=now,
        )
        tasks.update_task(
            task["id"],
            status="paused_safe_hold",
            safe_hold_reason="Waiting for your Grant approval.",
            next_run_at=None,
        )
        push.notify(
            str(task["user_id"]),
            "approval",
            "One quiet approval needed",
            outcome.summary,
            approval.get("approval_url") or "/console",
            now=now,
        )
        return {
            "status": "awaiting_approval",
            "task_id": task["id"],
            "run_id": run_id,
            "approval_id": approval_id,
            "approval_url": approval.get("approval_url") or "",
            "summary": outcome.summary,
            "duration_ms": duration,
        }

    if outcome.status == "succeeded":
        outcome.detail = dict(outcome.detail)
        outcome.detail["run_id"] = run_id
        next_run = clock.plus_minutes(int(task.get("schedule_minutes") or 60), now)
        tasks.update_task(
            task["id"],
            status="active",
            safe_hold_reason="",
            next_run_at=next_run,
            last_run_at=clock.iso(now),
            run_count=int(task.get("run_count") or 0) + 1,
            consecutive_failures=0,
            circuit_open_until=None,
        )
        _finish_run(run_id, "succeeded", outcome.summary, outcome.detail, duration_ms=duration, now=now)
        if source != "manual":
            referrals.verify_on_first_task(str(task["user_id"]), str(task["id"]), source, now)
        return {
            "status": "succeeded",
            "task_id": task["id"],
            "run_id": run_id,
            "summary": outcome.summary,
            "duration_ms": duration,
        }

    return _safe_hold(
        task,
        run_id,
        reason="Mira could not verify the result and stopped.",
        summary=outcome.summary,
        code="unverified",
        now=now,
        duration_ms=duration,
    )


def run_task_once(task_id: str, *, user_id: str | None = None, source: str = "manual", now=None, **kwargs: Any) -> dict[str, Any]:
    task = tasks.get_task(task_id, user_id)
    if not task:
        return {"status": "missing", "task_id": task_id}
    with db.transaction() as conn:
        pending = conn.execute(
            "SELECT COUNT(*) AS total FROM mira_approvals WHERE task_id = ? "
            "AND status IN ('pending', 'executing', 'uncertain')",
            (task_id,),
        ).fetchone()
    if pending and int(pending["total"] or 0) > 0:
        return {"status": "skipped", "reason": "approval_pending", "task_id": task_id}
    if task["status"] == "paused_user":
        return {"status": "skipped", "reason": "paused_by_user", "task_id": task_id}
    if task["status"] == "paused_safe_hold":
        if source != "manual":
            return {"status": "skipped", "reason": "safe_hold", "task_id": task_id}
        tasks.resume_task(task_id, str(task["user_id"]), now=now)
        task = tasks.get_task(task_id) or task
    if task["status"] != "active":
        return {"status": "skipped", "reason": "not_active", "task_id": task_id}
    # A manual/API run is a fresh intent every time, even when two requests land
    # in the same second. The unique suffix keeps the idempotency key distinct
    # while scheduler-driven runs stay deduplicated by their due slot.
    slot = f"{source}:{clock.iso(now)}:{security.new_id('run')}"
    return execute_task(task, source=source, now=now, slot=slot, **kwargs)


def claim_due(limit: int = 25, now=None) -> list[dict[str, Any]]:
    return tasks.claim_due_tasks(limit=limit, now=now)


# ------------------------------------------------------------------ approvals


def _approval_row(row: Any) -> dict[str, Any]:
    data = dict(row)
    data["action"] = security.safe_json_loads(data.get("action_json"), {}) or {}
    return data


def _claim_approval(approval_id: str, now) -> bool:
    with db.transaction() as conn:
        updated = conn.execute(
            "UPDATE mira_approvals SET status = 'executing', polled_at = ? WHERE id = ? AND status = 'pending'",
            (clock.iso(now), approval_id),
        )
        return updated.rowcount == 1


def _set_approval(approval_id: str, status: str, decision: str = "", *, now, polled=False) -> None:
    with db.transaction() as conn:
        if polled:
            conn.execute(
                "UPDATE mira_approvals SET polled_at = ?, attempts = attempts + 1 WHERE id = ?",
                (clock.iso(now), approval_id),
            )
        else:
            conn.execute(
                "UPDATE mira_approvals SET status = ?, decision = ?, decided_at = ?, polled_at = ? WHERE id = ?",
                (status, decision, clock.iso(now), clock.iso(now), approval_id),
            )


def _execute_approved_action(
    task: dict[str, Any], action: Mapping[str, Any], *, http_transport: HttpTransport | None
) -> str:
    kind = str(action.get("type") or "")
    user_id = str(task["user_id"])
    if kind == "send_message":
        channel = str(action.get("channel") or "email")
        recipient = _resolve_recipient(user_id, channel)
        text = security.scrub_text(action.get("text") or "", limit=1200)
        result = channels.send_reply(channel, recipient, text)
        if not result.get("delivered"):
            raise ExternalServiceError("The message channel is not configured.", "channel_not_configured")
        return f"Sent the approved {channel} reply."
    if kind == "purchase":
        checkout_url = str(action.get("checkout_url") or "")
        if not checkout_url.startswith("https://"):
            raise UncertaintyError("No verified checkout endpoint was configured.", "no_checkout_endpoint")
        status, _ = _http(
            "POST",
            checkout_url,
            headers={"idempotency-key": security.sha256_hex(f"mira:{task['id']}:{action.get('label','')}")[:40]},
            body={"source": "mira", "task_id": task["id"]},
            transport=http_transport,
        )
        if status not in {200, 201, 202, 204}:
            raise ExternalServiceError(f"The checkout endpoint answered HTTP {status}.", "checkout_failed")
        return "Completed the approved purchase request."
    raise UncertaintyError("The approved action type is unknown.", "unknown_action")


def _safe_hold_task(task_id: str, reason: str, code: str, now) -> None:
    task = tasks.get_task(task_id)
    if not task:
        return
    tasks.update_task(
        task_id,
        status="paused_safe_hold",
        safe_hold_reason=reason,
        next_run_at=None,
        consecutive_failures=int(task.get("consecutive_failures") or 0) + 1,
    )
    push.notify(
        str(task["user_id"]),
        "safe_hold",
        "Mira paused safely",
        f"{reason} Nothing was guessed or repeated.",
        "/console#safe-hold",
        now=now,
    )


def recover_stuck_approvals(now=None) -> int:
    """An ``executing`` row means the function died mid-action. Never replay it."""
    now = now or clock.utcnow()
    cutoff = clock.plus_minutes(-2, now)
    with db.transaction() as conn:
        rows = conn.execute(
            "SELECT * FROM mira_approvals WHERE status = 'executing' AND polled_at <= ? LIMIT 25",
            (cutoff,),
        ).fetchall()
        recovered = 0
        for row in rows:
            updated = conn.execute(
                "UPDATE mira_approvals SET status = 'uncertain', decision = 'uncertain', decided_at = ? "
                "WHERE id = ? AND status = 'executing'",
                (clock.iso(now), row["id"]),
            )
            if updated.rowcount == 1:
                recovered += 1
                conn.execute(
                    "UPDATE mira_task_runs SET status = 'paused_safe_hold', summary = ?, finished_at = ? "
                    "WHERE id = ? AND status IN ('running', 'awaiting_approval')",
                    ("Mira stopped mid-action and will not repeat it.", clock.iso(now), row["run_id"]),
                )
    for row in rows:
        _safe_hold_task(
            str(row["task_id"]),
            "Mira restarted during an approved action and stopped instead of repeating it.",
            "approval_uncertain",
            now,
        )
    return recovered


def poll_pending_approvals(
    limit: int = 25,
    *,
    now=None,
    grant_transport: grant_client.Transport | None = None,
    http_transport: HttpTransport | None = None,
) -> list[dict[str, Any]]:
    now = now or clock.utcnow()
    recover_stuck_approvals(now)
    with db.transaction() as conn:
        rows = conn.execute(
            "SELECT * FROM mira_approvals WHERE status = 'pending' ORDER BY requested_at ASC LIMIT ?",
            (max(1, min(100, int(limit))),),
        ).fetchall()
    results: list[dict[str, Any]] = []
    for row in rows:
        approval = _approval_row(row)
        try:
            status_body = grant_client.get_approval(
                str(approval["grant_request_id"]), transport=grant_transport
            )
        except grant_client.GrantUnavailable:
            attempts = int(approval.get("attempts") or 0) + 1
            _set_approval(str(approval["id"]), "pending", now=now, polled=True)
            if attempts >= _poll_max_attempts():
                _safe_hold_task(
                    str(approval["task_id"]),
                    "Grant could not confirm the decision, so Mira stopped instead of guessing.",
                    "grant_unreachable",
                    now,
                )
            results.append({"approval_id": approval["id"], "status": "pending", "reason": "grant_unavailable"})
            continue
        except grant_client.GrantRejected:
            _set_approval(str(approval["id"]), "pending", now=now, polled=True)
            results.append({"approval_id": approval["id"], "status": "pending", "reason": "grant_rejected"})
            continue

        decision = grant_client.decision_of(status_body)
        if decision == "approved" and status_body.get("signed_receipt") and not status_body.get("receipt_verified"):
            _set_approval(str(approval["id"]), "uncertain", "uncertain", now=now)
            _safe_hold_task(
                str(approval["task_id"]),
                "Grant's receipt could not be verified, so Mira stopped.",
                "receipt_unverified",
                now,
            )
            results.append({"approval_id": approval["id"], "status": "uncertain"})
            continue

        if decision == "approved":
            if not _claim_approval(str(approval["id"]), now):
                results.append({"approval_id": approval["id"], "status": "claimed_elsewhere"})
                continue
            task = tasks.get_task(str(approval["task_id"]))
            if not task:
                _set_approval(str(approval["id"]), "failed", "missing_task", now=now)
                results.append({"approval_id": approval["id"], "status": "failed", "reason": "missing_task"})
                continue
            try:
                summary = _execute_approved_action(
                    task, approval.get("action") or {}, http_transport=http_transport
                )
            except (ExternalServiceError, UncertaintyError, ExecutionError) as exc:
                _set_approval(str(approval["id"]), "uncertain", "uncertain", now=now)
                _safe_hold_task(
                    str(task["id"]),
                    "The approved action failed or became uncertain. Mira stopped without repeating it.",
                    getattr(exc, "code", "approved_action_failed"),
                    now,
                )
                results.append({"approval_id": approval["id"], "status": "uncertain", "reason": str(exc)})
                continue
            _set_approval(str(approval["id"]), "approved", "approved", now=now)
            with db.transaction() as conn:
                conn.execute(
                    "UPDATE mira_task_runs SET status = 'succeeded', summary = ?, finished_at = ?, "
                    "duration_ms = duration_ms WHERE id = ? AND status IN ('awaiting_approval', 'running')",
                    (summary, clock.iso(now), approval["run_id"]),
                )
            tasks.update_task(
                str(task["id"]),
                status="completed" if str((approval.get("action") or {}).get("type") or "") == "send_message" else "active",
                safe_hold_reason="",
                next_run_at=None
                if str((approval.get("action") or {}).get("type") or "") == "send_message"
                else clock.plus_minutes(int(task.get("schedule_minutes") or 60), now),
                last_run_at=clock.iso(now),
                run_count=int(task.get("run_count") or 0) + 1,
                consecutive_failures=0,
                circuit_open_until=None,
            )
            referrals.verify_on_first_task(str(task["user_id"]), str(task["id"]), "event", now)
            push.notify(
                str(task["user_id"]),
                "approved",
                "Approved and completed",
                summary,
                "/console",
                now=now,
            )
            results.append({"approval_id": approval["id"], "status": "approved", "summary": summary})
            continue

        if decision in {"rejected", "expired"}:
            _set_approval(str(approval["id"]), decision, decision, now=now)
            with db.transaction() as conn:
                conn.execute(
                    "UPDATE mira_task_runs SET status = ?, summary = ?, finished_at = ? WHERE id = ?",
                    (
                        "rejected" if decision == "rejected" else "expired",
                        "Grant decision: " + decision,
                        clock.iso(now),
                        approval["run_id"],
                    ),
                )
            task = tasks.get_task(str(approval["task_id"]))
            one_shot = str((approval.get("action") or {}).get("type") or "") == "send_message"
            if task and decision == "rejected":
                tasks.update_task(
                    str(task["id"]),
                    status="completed" if one_shot else "active",
                    safe_hold_reason="",
                    next_run_at=None
                    if one_shot
                    else clock.plus_minutes(int(task.get("schedule_minutes") or 60), now),
                )
                push.notify(
                    str(task["user_id"]),
                    "rejected",
                    "Mira respected your decision",
                    "Nothing was sent." if one_shot else "Nothing was sent. The task is active again.",
                    "/console",
                    now=now,
                )
            elif task:
                _safe_hold_task(
                    str(task["id"]),
                    "The approval window expired before a decision.",
                    "approval_expired",
                    now,
                )
            results.append({"approval_id": approval["id"], "status": decision})
            continue

        expires = clock.parse(str(approval.get("expires_at") or ""))
        if expires and expires <= clock.as_utc(now):
            _set_approval(str(approval["id"]), "expired", "expired", now=now)
            with db.transaction() as conn:
                conn.execute(
                    "UPDATE mira_task_runs SET status = 'expired', summary = ?, finished_at = ? WHERE id = ?",
                    ("Grant approval expired.", clock.iso(now), approval["run_id"]),
                )
            _safe_hold_task(
                str(approval["task_id"]),
                "The approval window expired before a decision.",
                "approval_expired",
                now,
            )
            results.append({"approval_id": approval["id"], "status": "expired"})
            continue

        _set_approval(str(approval["id"]), "pending", now=now, polled=True)
        results.append({"approval_id": approval["id"], "status": "pending"})
    return results


# ----------------------------------------------------------------------- ticks


def run_tick(
    limit: int = 25,
    *,
    now=None,
    grant_transport: grant_client.Transport | None = None,
    http_transport: HttpTransport | None = None,
    max_seconds: float | None = None,
) -> dict[str, Any]:
    """One bounded serverless pass: recover, poll approvals, run due tasks, exit."""
    now = now or clock.utcnow()
    started = time.monotonic()
    budget = None if max_seconds is None else max(1.0, float(max_seconds))
    stats: dict[str, Any] = {
        "ok": True,
        "at": clock.iso(now),
        "claimed": 0,
        "succeeded": 0,
        "awaiting_approval": 0,
        "paused_safe_hold": 0,
        "skipped": 0,
        "quota": 0,
        "approvals": 0,
        "recovered": 0,
        "deferred": 0,
    }
    stats["recovered"] = recover_stuck_approvals(now)
    polled = poll_pending_approvals(
        25, now=now, grant_transport=grant_transport, http_transport=http_transport
    )
    stats["approvals"] = len([item for item in polled if item.get("status") in {"approved", "rejected", "expired"}])
    claimed = claim_due(limit, now)
    stats["claimed"] = len(claimed)
    for task in claimed:
        remaining = None if budget is None else budget - (time.monotonic() - started)
        if remaining is not None and remaining < 1.0:
            # Claimed tasks stay due (only last_claimed_at changes), so the next
            # tick picks them up without double-running the current slot.
            stats["deferred"] += 1
            continue
        result = execute_task(
            task,
            source="cron",
            now=now,
            grant_transport=grant_transport,
            http_transport=http_transport,
            timeout_seconds=None if remaining is None else max(1.0, min(_timeout_seconds(), remaining)),
        )
        status = str(result.get("status") or "skipped")
        if status in stats:
            stats[status] += 1
        else:
            stats["skipped"] += 1
    return stats
