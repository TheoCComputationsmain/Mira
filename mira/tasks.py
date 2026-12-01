"""Task templates, persistence, memory, and due-task claiming."""
from __future__ import annotations

import json
from datetime import date
from typing import Any

from . import accounts, clock, db, plans, security


class TaskError(ValueError):
    """A task payload or quota is invalid; safe to show to the user."""

    def __init__(self, message: str, code: str = "invalid_task") -> None:
        super().__init__(message)
        self.code = code


TASK_TEMPLATES: dict[str, dict[str, Any]] = {
    "price_watch": {
        "id": "price_watch",
        "title": "Price & Ticket Drop Watcher",
        "tagline": "Checks a page while you sleep and only pings you on a real change.",
        "icon": "watch",
        "default_schedule_minutes": 60,
        "action": "watch_page",
        "fields": ("url", "label", "auto_purchase"),
        "example": {
            "url": "https://example.com/concert-tickets",
            "label": "Concert tickets",
            "auto_purchase": False,
        },
    },
    "auto_reply": {
        "id": "auto_reply",
        "title": "Offline Auto-Reply & Follow-Up",
        "tagline": "Drafts and sends a calm reply through Grant's approval checkpoint.",
        "icon": "reply",
        "default_schedule_minutes": 60,
        "action": "send_message",
        "fields": ("channel", "message"),
        "example": {
            "channel": "email",
            "message": "Thanks for writing in. I'm away right now and will follow up tomorrow morning.",
        },
    },
    "bills_deadline": {
        "id": "bills_deadline",
        "title": "Daily Bills & Deadlines Brief",
        "tagline": "A quiet morning list of what is due in the next seven days.",
        "icon": "calendar",
        "default_schedule_minutes": 1440,
        "action": "brief_deadlines",
        "fields": ("items",),
        "example": {
            "items": [
                {"label": "Electricity bill", "due": "2026-12-05"},
                {"label": "Domain renewal", "due": "2026-12-09"},
            ]
        },
    },
}

ALWAYS_SENSITIVE = {"send_message", "purchase", "delete", "publish", "transfer", "pay"}


def template_catalog() -> list[dict[str, Any]]:
    return [dict(TASK_TEMPLATES[key]) for key in TASK_TEMPLATES]


def template(template_id: str) -> dict[str, Any]:
    return dict(TASK_TEMPLATES.get(str(template_id or "").strip().lower(), TASK_TEMPLATES["price_watch"]))


def _clean_text(value: Any, limit: int = 500) -> str:
    return security.scrub_text(str(value or "").strip(), limit=limit)


def normalize_payload(template_id: str, payload: Any) -> dict[str, Any]:
    selected = template(template_id)
    data = payload if isinstance(payload, dict) else {}
    if isinstance(payload, str):
        try:
            data = json.loads(payload)
        except ValueError:
            data = {}
    if selected["id"] == "price_watch":
        url = str(data.get("url") or "").strip()
        if not url.startswith("https://") or len(url) > 1000:
            raise TaskError("Add a secure https:// page for the watcher.", "invalid_url")
        return {
            "url": url,
            "label": _clean_text(data.get("label") or "Watched page", 120),
            "auto_purchase": bool(data.get("auto_purchase")),
            "checkout_url": str(data.get("checkout_url") or "")[:1000] if data.get("checkout_url") else "",
        }
    if selected["id"] == "auto_reply":
        channel = str(data.get("channel") or "email").strip().lower()
        if channel not in {"email", "telegram", "whatsapp"}:
            raise TaskError("Choose email, Telegram, or WhatsApp.", "invalid_channel")
        message = _clean_text(data.get("message") or "", 1200)
        if len(message) < 3:
            raise TaskError("Write the reply Mira should send.", "missing_message")
        recipient = _clean_text(data.get("to") or "", 254)
        return {"channel": channel, "message": message, "to": recipient}
    items: list[dict[str, str]] = []
    raw_items = data.get("items")
    if isinstance(raw_items, str):
        raw_items = [line for line in raw_items.splitlines() if line.strip()]
    if isinstance(raw_items, list):
        for raw in raw_items[:50]:
            if isinstance(raw, str):
                label, _, due = raw.partition("|")
                raw = {"label": label, "due": due}
            if not isinstance(raw, dict):
                continue
            label = _clean_text(raw.get("label") or "Deadline", 120)
            due = str(raw.get("due") or "").strip()
            try:
                due = date.fromisoformat(due).isoformat()
            except ValueError:
                continue
            items.append({"label": label, "due": due})
    return {"items": items}


def _task_row(row: Any) -> dict[str, Any] | None:
    if row is None:
        return None
    data = dict(row)
    data["payload"] = security.safe_json_loads(data.get("payload_json"), {}) or {}
    return data


def get_task(task_id: str, user_id: str | None = None) -> dict[str, Any] | None:
    if not task_id:
        return None
    with db.transaction() as conn:
        if user_id:
            row = conn.execute(
                "SELECT * FROM mira_tasks WHERE id = ? AND user_id = ?", (task_id, user_id)
            ).fetchone()
        else:
            row = conn.execute("SELECT * FROM mira_tasks WHERE id = ?", (task_id,)).fetchone()
    return _task_row(row)


def list_tasks(user_id: str, limit: int = 100, include_cancelled: bool = False) -> list[dict[str, Any]]:
    clause = "" if include_cancelled else " AND status <> 'cancelled'"
    with db.transaction() as conn:
        rows = conn.execute(
            "SELECT * FROM mira_tasks WHERE user_id = ?" + clause + " ORDER BY created_at DESC LIMIT ?",
            (user_id, max(1, min(300, int(limit)))),
        ).fetchall()
    return [_task_row(row) or {} for row in rows]


def create_task(
    user: dict[str, Any],
    template_id: str,
    payload: Any = None,
    *,
    title: str = "",
    schedule_minutes: int | None = None,
    now=None,
) -> dict[str, Any]:
    now = now or clock.utcnow()
    user_id = str(user.get("id") or "")
    if not user_id:
        raise TaskError("Sign in first.", "unauthorized")
    selected = template(template_id)
    normalized = normalize_payload(selected["id"], payload)
    quota = accounts.quota_for(user, now)
    if not quota["allowed"]:
        raise TaskError(quota["reason"] or "Task limit reached.", "quota")
    tier_name = plans.effective_tier(str(user.get("tier") or "free"), user.get("tier_expires_at"), now)
    minutes = plans.clamp_schedule(tier_name, schedule_minutes or selected["default_schedule_minutes"])
    task_id = security.new_id("tsk")
    moment = clock.iso(now)
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO mira_tasks (
                id, user_id, title, template, status, schedule_minutes, next_run_at,
                last_run_at, last_claimed_at, run_count, consecutive_failures,
                circuit_open_until, safe_hold_reason, payload_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, 'active', ?, ?, NULL, NULL, 0, 0, NULL, '', ?, ?, ?)
            """,
            (
                task_id,
                user_id,
                _clean_text(title or selected["title"], 160) or selected["title"],
                selected["id"],
                minutes,
                clock.plus_minutes(1, now),
                json.dumps(normalized, separators=(",", ":"), sort_keys=True),
                moment,
                moment,
            ),
        )
    accounts.audit(user_id, "task.created", {"template": selected["id"], "schedule": minutes})
    return get_task(task_id, user_id) or {}


def update_task(task_id: str, **fields: Any) -> None:
    if not fields:
        return
    allowed = {
        "status",
        "next_run_at",
        "last_run_at",
        "last_claimed_at",
        "run_count",
        "consecutive_failures",
        "circuit_open_until",
        "safe_hold_reason",
        "schedule_minutes",
        "title",
        "payload_json",
    }
    clean = {key: value for key, value in fields.items() if key in allowed}
    if not clean:
        return
    clean["updated_at"] = clock.iso()
    assignments = ", ".join(f"{key} = ?" for key in clean)
    with db.transaction() as conn:
        conn.execute(
            f"UPDATE mira_tasks SET {assignments} WHERE id = ?",
            tuple(clean.values()) + (task_id,),
        )


def set_status(task_id: str, status: str, *, reason: str = "", now=None) -> None:
    fields: dict[str, Any] = {"status": status, "safe_hold_reason": reason if status == "paused_safe_hold" else ""}
    if status == "active":
        fields.update(
            {
                "next_run_at": clock.iso(now),
                "consecutive_failures": 0,
                "circuit_open_until": None,
            }
        )
    update_task(task_id, **fields)


def resume_task(task_id: str, user_id: str, now=None) -> dict[str, Any] | None:
    task = get_task(task_id, user_id)
    if not task:
        return None
    if task["status"] not in {"paused_safe_hold", "paused_user"}:
        raise TaskError("This task is already running.", "not_paused")
    set_status(task_id, "active", now=now)
    accounts.audit(user_id, "task.resumed", {"task_id": task_id})
    return get_task(task_id, user_id)


def pause_task(task_id: str, user_id: str, now=None) -> dict[str, Any] | None:
    task = get_task(task_id, user_id)
    if not task:
        return None
    update_task(task_id, status="paused_user", safe_hold_reason="Paused by you.")
    accounts.audit(user_id, "task.paused", {"task_id": task_id})
    return get_task(task_id, user_id)


def cancel_task(task_id: str, user_id: str, now=None) -> dict[str, Any] | None:
    task = get_task(task_id, user_id)
    if not task:
        return None
    update_task(task_id, status="cancelled", next_run_at=None, safe_hold_reason="")
    accounts.audit(user_id, "task.cancelled", {"task_id": task_id})
    return get_task(task_id, user_id)


def claim_due_tasks(limit: int = 25, now=None) -> list[dict[str, Any]]:
    """Claim a bounded due batch without double-running across instances.

    Neon uses the required ``FOR UPDATE SKIP LOCKED`` pattern. SQLite uses its
    process lock and the same ordering, which keeps local tests deterministic.
    """
    now = now or clock.utcnow()
    bounded = max(1, min(200, int(limit)))
    moment = clock.iso(now)
    claimed: list[dict[str, Any]] = []
    with db.transaction() as conn:
        if db.postgres_enabled():
            rows = conn.execute(
                "SELECT * FROM mira_tasks WHERE next_run_at::timestamptz <= NOW() "
                "AND status = 'active' ORDER BY next_run_at ASC LIMIT ? FOR UPDATE SKIP LOCKED",
                (bounded,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM mira_tasks WHERE next_run_at <= ? AND status = 'active' "
                "ORDER BY next_run_at ASC LIMIT ?",
                (moment, bounded),
            ).fetchall()
        for row in rows:
            updated = conn.execute(
                "UPDATE mira_tasks SET last_claimed_at = ?, updated_at = ? "
                "WHERE id = ? AND status = 'active'",
                (moment, moment, row["id"]),
            )
            if updated.rowcount == 1:
                claimed.append(_task_row(row) or {})
    return claimed


def count_runs_since(user_id: str, since_iso: str, statuses: tuple[str, ...] | None = None) -> int:
    sql = "SELECT COUNT(*) AS total FROM mira_task_runs WHERE user_id = ? AND started_at >= ?"
    params: list[Any] = [user_id, since_iso]
    if statuses:
        sql += " AND status IN (" + ",".join("?" for _ in statuses) + ")"
        params.extend(statuses)
    with db.transaction() as conn:
        row = conn.execute(sql, tuple(params)).fetchone()
    return int(row["total"] if row else 0)


# --------------------------------------------------------------------------- memory


def memory_get(user_id: str, kind: str, key: str) -> dict[str, Any] | None:
    with db.transaction() as conn:
        row = conn.execute(
            "SELECT * FROM mira_memory WHERE user_id = ? AND kind = ? AND mem_key = ?",
            (user_id, kind, key),
        ).fetchone()
    return dict(row) if row else None


def memory_set(user_id: str, kind: str, key: str, content: str, now=None) -> dict[str, Any]:
    now = now or clock.utcnow()
    moment = clock.iso(now)
    safe = security.scrub_text(content, limit=8000)
    digest = security.sha256_hex(safe)
    with db.transaction() as conn:
        existing = conn.execute(
            "SELECT id FROM mira_memory WHERE user_id = ? AND kind = ? AND mem_key = ?",
            (user_id, kind, key),
        ).fetchone()
        if existing:
            conn.execute(
                "UPDATE mira_memory SET content = ?, content_hash = ?, updated_at = ? WHERE id = ?",
                (safe, digest, moment, existing["id"]),
            )
        else:
            conn.execute(
                "INSERT INTO mira_memory (id, user_id, kind, mem_key, content, content_hash, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (security.new_id("mem"), user_id, kind, key, safe, digest, moment, moment),
            )
    return {"content": safe, "content_hash": digest}
