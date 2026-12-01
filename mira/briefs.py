"""Morning "While You Slept" briefs and shareable proof cards."""
from __future__ import annotations

import json
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from . import accounts, clock, db, plans, push, security, tasks

GENERIC_TITLES = {
    "price_watch": "Price & Ticket Drop Watcher",
    "auto_reply": "Offline Auto-Reply & Follow-Up",
    "bills_deadline": "Daily Bills & Deadlines Brief",
}


def _existing(user_id: str, day: str) -> dict[str, Any] | None:
    with db.transaction() as conn:
        row = conn.execute(
            "SELECT * FROM mira_briefs WHERE user_id = ? AND day = ? LIMIT 1", (user_id, day)
        ).fetchone()
    if not row:
        return None
    data = dict(row)
    data["summary"] = security.safe_json_loads(data.get("summary_json"), {}) or {}
    return data


def _runs(user_id: str, since: str) -> list[dict[str, Any]]:
    with db.transaction() as conn:
        rows = conn.execute(
            "SELECT r.*, t.title AS task_title, t.template AS task_template "
            "FROM mira_task_runs r LEFT JOIN mira_tasks t ON t.id = r.task_id "
            "WHERE r.user_id = ? AND r.started_at >= ? ORDER BY r.started_at DESC LIMIT 60",
            (user_id, since),
        ).fetchall()
    return [dict(row) for row in rows]


def _upcoming(user_id: str, now) -> list[dict[str, Any]]:
    with db.transaction() as conn:
        rows = conn.execute(
            "SELECT id, title, template, status, next_run_at, safe_hold_reason FROM mira_tasks "
            "WHERE user_id = ? AND status IN ('active', 'paused_safe_hold') "
            "ORDER BY next_run_at ASC LIMIT 5",
            (user_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def build_summary(user: dict[str, Any], now=None) -> dict[str, Any]:
    now = now or clock.utcnow()
    since = clock.plus_minutes(-24 * 60, now)
    runs = _runs(str(user["id"]), since)
    completed = [run for run in runs if run["status"] == "succeeded"]
    paused = [run for run in runs if run["status"] == "paused_safe_hold"]
    awaiting = [run for run in runs if run["status"] == "awaiting_approval"]
    quota = accounts.quota_for(user, now)
    items = []
    for run in runs[:8]:
        items.append(
            {
                "title": run.get("task_title") or GENERIC_TITLES.get(str(run.get("task_template") or ""), "Task"),
                "template": run.get("task_template") or "",
                "status": run.get("status") or "",
                "summary": run.get("summary") or "",
                "at": run.get("started_at") or "",
            }
        )
    holds = []
    for run in paused[:4]:
        holds.append(
            {
                "title": run.get("task_title") or "Task",
                "summary": run.get("summary") or "Mira paused safely.",
                "task_id": run.get("task_id") or "",
            }
        )
    return {
        "completed": len(completed),
        "paused": len(paused),
        "awaiting_approval": len(awaiting),
        "runs": len(runs),
        "items": items,
        "holds": holds,
        "upcoming": _upcoming(str(user["id"]), now),
        "quota": quota,
        "tier": quota.get("tier"),
        "tier_name": quota.get("tier_name"),
    }


def _new_proof_code() -> str:
    for _ in range(8):
        code = security.new_code(10)
        with db.transaction() as conn:
            clash = conn.execute("SELECT id FROM mira_briefs WHERE proof_code = ? LIMIT 1", (code,)).fetchone()
        if not clash:
            return code
    return security.new_code(14)


def ensure_brief(user: dict[str, Any], now=None, base_url: str = "") -> dict[str, Any]:
    now = now or clock.utcnow()
    day = clock.day_key(now)
    summary = build_summary(user, now)
    proof_code = _new_proof_code()
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO mira_briefs (id, user_id, day, proof_code, summary_json, share_url, created_at) "
            "VALUES (?, ?, ?, ?, ?, '', ?) ON CONFLICT (user_id, day) DO UPDATE SET "
            "summary_json = excluded.summary_json",
            (
                security.new_id("brf"),
                str(user["id"]),
                day,
                proof_code,
                json.dumps(summary, separators=(",", ":"), sort_keys=True),
                clock.iso(now),
            ),
        )
    brief = _existing(str(user["id"]), day) or {}
    # The daily proof code is stable: never point the share URL at a code that
    # was generated but not stored for this user's day.
    stored_code = str(brief.get("proof_code") or proof_code)
    share_url = (
        f"{base_url.rstrip('/')}/proof/{stored_code}" if base_url else f"/proof/{stored_code}"
    )
    with db.transaction() as conn:
        conn.execute(
            "UPDATE mira_briefs SET share_url = ? WHERE user_id = ? AND day = ?",
            (share_url, str(user["id"]), day),
        )
    brief["share_url"] = share_url
    return brief


def get_brief(user: dict[str, Any], now=None, base_url: str = "") -> dict[str, Any]:
    now = now or clock.utcnow()
    day = clock.day_key(now)
    existing = _existing(str(user["id"]), day)
    if existing:
        existing["share_url"] = (
            f"{base_url.rstrip('/')}/proof/{existing['proof_code']}" if base_url else f"/proof/{existing['proof_code']}"
        )
        return existing
    return ensure_brief(user, now, base_url)


def brief_by_code(code: str) -> dict[str, Any] | None:
    with db.transaction() as conn:
        row = conn.execute("SELECT * FROM mira_briefs WHERE proof_code = ? LIMIT 1", (str(code or "").upper(),)).fetchone()
    if not row:
        return None
    data = dict(row)
    data["summary"] = security.safe_json_loads(data.get("summary_json"), {}) or {}
    return data


def share_text(brief: dict[str, Any]) -> str:
    summary = brief.get("summary") or {}
    completed = int(summary.get("completed") or 0)
    tier = str(summary.get("tier_name") or "Mira")
    return (
        f"While I slept, Mira completed {completed} background task(s) on the {tier} plan. "
        f"Proof card: {brief.get('share_url') or '/proof/' + str(brief.get('proof_code') or '')}"
    )


def _wrap(text: str, width: int = 44, limit: int = 3) -> list[str]:
    words = str(text or "").split()
    lines: list[str] = []
    current = ""
    for word in words:
        if len(current) + len(word) + 1 > width and current:
            lines.append(current)
            current = word
            if len(lines) >= limit:
                break
        else:
            current = f"{current} {word}".strip()
    if current and len(lines) < limit:
        lines.append(current)
    return lines or [""]


def proof_svg(brief: dict[str, Any]) -> str:
    summary = brief.get("summary") or {}
    completed = int(summary.get("completed") or 0)
    paused = int(summary.get("paused") or 0)
    day = str(brief.get("day") or clock.day_key())
    code = str(brief.get("proof_code") or "")
    tier = str(summary.get("tier_name") or "Mira")
    items = summary.get("items") or []
    top = items[:3]
    lines: list[str] = []
    y = 520
    for item in top:
        title = _wrap(item.get("title") or "Task", 48, 1)[0]
        detail = _wrap(item.get("summary") or "", 52, 1)[0]
        lines.append(f'<text x="96" y="{y}" font-family="Georgia, serif" font-size="34" fill="#241C18">{xml_escape(title)}</text>')
        lines.append(f'<text x="96" y="{y + 42}" font-family="Helvetica, Arial, sans-serif" font-size="22" fill="#7A6A5F">{xml_escape(detail)}</text>')
        y += 118
    if not top:
        lines.append('<text x="96" y="540" font-family="Helvetica, Arial, sans-serif" font-size="24" fill="#7A6A5F">No tasks ran yet. The next morning will be quieter.</text>')
    hold_line = (
        f'<text x="96" y="{y + 30}" font-family="Helvetica, Arial, sans-serif" font-size="22" fill="#A0522D">'
        f"{paused} task(s) held safely for your decision.</text>"
        if paused
        else ""
    )
    svg = f'''<svg xmlns="http://www.w3.org/2000/svg" width="1080" height="1350" viewBox="0 0 1080 1350" role="img" aria-label="Mira morning proof card">
  <rect width="1080" height="1350" fill="#F7F3EC"/>
  <rect x="48" y="48" width="984" height="1254" rx="28" fill="#FFFDF8" stroke="#E4DACB" stroke-width="2"/>
  <circle cx="96" cy="120" r="10" fill="#6E7F5C"/>
  <text x="120" y="128" font-family="Helvetica, Arial, sans-serif" font-size="22" letter-spacing="6" fill="#6E7F5C">WHILE YOU SLEPT</text>
  <text x="96" y="248" font-family="Georgia, serif" font-size="84" fill="#241C18">{completed}</text>
  <text x="96" y="300" font-family="Georgia, serif" font-size="40" fill="#241C18">background task(s) completed</text>
  <text x="96" y="360" font-family="Helvetica, Arial, sans-serif" font-size="24" fill="#7A6A5F">{xml_escape(day)} · {xml_escape(tier)} plan</text>
  <line x1="96" y1="410" x2="984" y2="410" stroke="#E4DACB" stroke-width="2"/>
  {''.join(lines)}
  {hold_line}
  <line x1="96" y1="1180" x2="984" y2="1180" stroke="#E4DACB" stroke-width="2"/>
  <text x="96" y="1240" font-family="Georgia, serif" font-size="36" fill="#241C18">Mira</text>
  <text x="96" y="1276" font-family="Helvetica, Arial, sans-serif" font-size="22" fill="#7A6A5F">always on · proof {xml_escape(code)}</text>
</svg>'''
    return svg


def run_morning_briefs(now=None, base_url: str = "", limit: int = 200) -> dict[str, Any]:
    now = now or clock.utcnow()
    day = clock.day_key(now)
    with db.transaction() as conn:
        rows = conn.execute(
            "SELECT u.* FROM mira_users u WHERE EXISTS "
            "(SELECT 1 FROM mira_tasks t WHERE t.user_id = u.id AND t.status <> 'cancelled') "
            "ORDER BY u.created_at ASC LIMIT ?",
            (max(1, min(500, int(limit))),),
        ).fetchall()
    created = 0
    delivered = 0
    for row in rows:
        user = accounts.refresh_tier(dict(row), now) or dict(row)
        existed = _existing(str(user["id"]), day) is not None
        brief = ensure_brief(user, now, base_url)
        if existed:
            continue
        created += 1
        push.notify(
            str(user["id"]),
            "morning_brief",
            "Your Morning Brief is ready",
            f"While you slept, {int((brief.get('summary') or {}).get('completed') or 0)} task(s) completed.",
            f"/proof/{brief.get('proof_code')}",
            now=now,
        )
        delivered += 1
    return {"ok": True, "briefs": created, "users": len(rows), "notified": delivered, "day": day}
