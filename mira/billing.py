"""Cashfree billing events, exactly-once plan application, and recovery.

A webhook is stored first (idempotent by ``event_key``) and only then applied.
Each event is claimed atomically before ``set_tier`` runs, so two concurrent
webhooks cannot grant the same month twice. If the process dies between the
claim and the tier update, ``applied_at`` stays null and the next sign-in
reconciles it.
"""
from __future__ import annotations

import json
from typing import Any, Mapping

from . import accounts, clock, db, plans, security


def _row(value: Any) -> dict[str, Any] | None:
    return dict(value) if value is not None else None


def record_event(parsed: Mapping[str, Any], now=None) -> dict[str, Any]:
    now = now or clock.utcnow()
    event_key = str(parsed.get("event_key") or "")[:160]
    if not event_key:
        return {"recorded": False, "reason": "missing_event_key"}
    plan = str(parsed.get("plan") or "")
    if plan not in plans.ORDER:
        plan = ""
    success = bool(parsed.get("success")) and bool(plan)
    status = "success" if success else "ignored"
    digest = security.sha256_hex(
        json.dumps(
            {
                "plan": plan,
                "amount": parsed.get("amount") or 0,
                "currency": parsed.get("currency") or "",
                "ref": parsed.get("payment_ref") or "",
            },
            separators=(",", ":"),
            sort_keys=True,
        )
    )
    with db.transaction() as conn:
        inserted = conn.execute(
            "INSERT OR IGNORE INTO mira_billing_events "
            "(id, provider, event_key, user_id, email_hash, plan, amount, currency, "
            "status, payload_hash, created_at, applied_at) "
            "VALUES (?, 'cashfree', ?, NULL, ?, ?, ?, ?, ?, ?, ?, NULL)",
            (
                security.new_id("bil"),
                event_key,
                str(parsed.get("email_hash") or "") or None,
                plan or None,
                float(parsed.get("amount") or 0.0),
                str(parsed.get("currency") or "INR")[:8],
                status,
                digest,
                clock.iso(now),
            ),
        )
        recorded = inserted.rowcount == 1
    if not recorded:
        return {"recorded": False, "reason": "duplicate"}
    applied: list[dict[str, Any]] = []
    if success:
        email = str(parsed.get("email") or "")
        user = accounts.get_user_by_email(email) if email else None
        if user:
            applied = _apply_for_user(user, event_key=event_key, now=now)
    accounts.audit(None, "billing.event", {"plan": plan, "success": success})
    return {
        "recorded": True,
        "success": success,
        "plan": plan,
        "applied": applied,
    }


def _claim_event(event_id: str, user_id: str, now) -> bool:
    with db.transaction() as conn:
        claimed = conn.execute(
            "UPDATE mira_billing_events SET user_id = ? "
            "WHERE id = ? AND applied_at IS NULL AND (user_id IS NULL OR user_id = ?)",
            (user_id, event_id, user_id),
        )
        return claimed.rowcount == 1


def _mark_applied(event_id: str, tier_name: str, now) -> None:
    with db.transaction() as conn:
        conn.execute(
            "UPDATE mira_billing_events SET applied_at = ?, plan = COALESCE(plan, ?) WHERE id = ?",
            (clock.iso(now), tier_name, event_id),
        )


def _apply_rows(rows: list[dict[str, Any]], user: dict[str, Any], now) -> list[dict[str, Any]]:
    user_id = str(user.get("id") or "")
    applied: list[dict[str, Any]] = []
    for row in rows:
        plan = str(row.get("plan") or "")
        if plan not in plans.ORDER or plan == "free":
            continue
        if not _claim_event(str(row["id"]), user_id, now):
            continue
        try:
            actual = accounts.set_tier(user_id, plan, source="cashfree", days=31, now=now)
        except ValueError:
            continue
        _mark_applied(str(row["id"]), actual, now)
        applied.append(
            {
                "event_key": str(row.get("event_key") or ""),
                "plan": plan,
                "actual_tier": actual,
                "amount": float(row.get("amount") or 0.0),
                "currency": str(row.get("currency") or "INR"),
            }
        )
        accounts.audit(user_id, "billing.applied", {"plan": plan, "tier": actual})
    return applied


def _select(where: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
    with db.transaction() as conn:
        rows = conn.execute(
            "SELECT * FROM mira_billing_events WHERE applied_at IS NULL AND status = 'success' "
            "AND plan IS NOT NULL AND plan <> '' AND " + where + " ORDER BY created_at ASC LIMIT 20",
            params,
        ).fetchall()
    return [dict(row) for row in rows]


def _apply_for_user(
    user: dict[str, Any], *, event_key: str = "", now=None
) -> list[dict[str, Any]]:
    now = now or clock.utcnow()
    user_id = str(user.get("id") or "")
    email_hash = str(user.get("email_hash") or "")
    if event_key:
        rows = _select(
            "event_key = ? AND (user_id = ? OR (user_id IS NULL AND email_hash = ?))",
            (event_key[:160], user_id, email_hash),
        )
    else:
        rows = _select(
            "user_id = ? OR (user_id IS NULL AND email_hash <> '' AND email_hash = ?)",
            (user_id, email_hash),
        )
    return _apply_rows(rows, user, now)


def claim_for_user(user: dict[str, Any], now=None) -> list[dict[str, Any]]:
    """Apply every unclaimed successful payment that matches this identity."""
    return _apply_for_user(user, now=now)


def claim_reference(user: dict[str, Any], reference: str, now=None) -> list[dict[str, Any]]:
    reference = str(reference or "").strip()
    if not reference:
        return claim_for_user(user, now=now)
    return _apply_for_user(user, event_key=reference, now=now)


def recent_events(user_id: str, limit: int = 10) -> list[dict[str, Any]]:
    with db.transaction() as conn:
        rows = conn.execute(
            "SELECT * FROM mira_billing_events WHERE user_id = ? ORDER BY created_at DESC LIMIT ?",
            (user_id, max(1, min(50, int(limit)))),
        ).fetchall()
    return [dict(row) for row in rows]
