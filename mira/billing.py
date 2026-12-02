"""Cashfree billing events, exactly-once plan application, and recovery.

A webhook is stored first (idempotent by ``event_key``) and only then applied.
Each event is claimed atomically before ``set_tier`` runs, so two concurrent
webhooks cannot grant the same month twice. If the process dies between the
claim and the tier update, ``applied_at`` stays null and the next sign-in
reconciles it.
"""
from __future__ import annotations

import json
import re
from typing import Any, Mapping

from . import accounts, clock, db, plans, security

EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[A-Za-z]{2,24}$")
REFERENCE_CLEAN = re.compile(r"[^A-Za-z0-9_.:@-]")
PROVIDERS = frozenset({"cashfree", "operator"})


def _row(value: Any) -> dict[str, Any] | None:
    return dict(value) if value is not None else None


def mask_reference(reference: str) -> str:
    """Never render a full provider reference in the UI."""
    value = str(reference or "").strip()
    if len(value) <= 4:
        return "•" * len(value)
    return value[:2] + "•" * max(3, len(value) - 6) + value[-4:]


def record_event(
    parsed: Mapping[str, Any], *, provider: str = "cashfree", now=None
) -> dict[str, Any]:
    now = now or clock.utcnow()
    provider = str(provider or "cashfree")[:24]
    if provider not in PROVIDERS:
        provider = "cashfree"
    event_key = str(parsed.get("event_key") or "")[:160]
    if not event_key:
        return {"recorded": False, "reason": "missing_event_key"}
    plan = str(parsed.get("plan") or "")
    if plan not in plans.ORDER:
        plan = ""
    success = bool(parsed.get("success")) and bool(plan)
    status = "success" if success else "ignored"
    payment_ref = REFERENCE_CLEAN.sub("", str(parsed.get("payment_ref") or ""))[:160]
    digest = security.sha256_hex(
        json.dumps(
            {
                "plan": plan,
                "amount": parsed.get("amount") or 0,
                "currency": parsed.get("currency") or "",
                "ref": payment_ref,
            },
            separators=(",", ":"),
            sort_keys=True,
        )
    )
    with db.transaction() as conn:
        inserted = conn.execute(
            "INSERT OR IGNORE INTO mira_billing_events "
            "(id, provider, event_key, user_id, email_hash, plan, amount, currency, "
            "status, payload_hash, payment_ref, created_at, applied_at) "
            "VALUES (?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
            (
                security.new_id("bil"),
                provider,
                event_key,
                str(parsed.get("email_hash") or "") or None,
                plan or None,
                float(parsed.get("amount") or 0.0),
                str(parsed.get("currency") or "INR")[:8],
                status,
                digest,
                payment_ref or None,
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
    accounts.audit(None, "billing.event", {"plan": plan, "success": success, "provider": provider})
    return {
        "recorded": True,
        "success": success,
        "plan": plan,
        "applied": applied,
        "provider": provider,
    }


def record_operator_payment(
    email: str,
    plan: str,
    reference: str,
    *,
    amount: Any = None,
    currency: str = "INR",
    now=None,
) -> dict[str, Any]:
    """Idempotently record an externally collected payment.

    This mirrors AgentGrid's operator workflow: money changes hands outside the
    platform, the operator records the provider reference, and the matching Mira
    account is upgraded automatically. Repeating the same reference is a no-op.
    """
    normalized = accounts.normalize_email(email)
    if not EMAIL_RE.fullmatch(normalized):
        return {"recorded": False, "reason": "invalid_email"}
    selected = plans.tier(plan)
    if selected.id == "free":
        return {"recorded": False, "reason": "invalid_plan"}
    cleaned_ref = REFERENCE_CLEAN.sub("", str(reference or "").strip())[:120]
    if not cleaned_ref:
        return {"recorded": False, "reason": "missing_reference"}
    code = str(currency or "INR").strip().upper()
    if code not in {"INR", "USD"}:
        code = "INR"
    try:
        paid = float(amount) if amount not in (None, "") else float(
            selected.monthly_inr if code == "INR" else selected.monthly_usd
        )
    except (TypeError, ValueError):
        return {"recorded": False, "reason": "invalid_amount"}
    if paid < 0:
        return {"recorded": False, "reason": "invalid_amount"}
    parsed = {
        "event_key": f"operator:{cleaned_ref}"[:160],
        "event_type": "OPERATOR_RECORD",
        "success": True,
        "plan": selected.id,
        "email": normalized,
        "email_hash": security.hash_email(normalized),
        "currency": code,
        "amount": paid,
        "payment_ref": cleaned_ref,
    }
    result = record_event(parsed, provider="operator", now=now)
    result["reference"] = cleaned_ref
    return result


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
    reference = REFERENCE_CLEAN.sub("", str(reference or "").strip())[:160]
    if not reference:
        return claim_for_user(user, now=now)
    now = now or clock.utcnow()
    user_id = str(user.get("id") or "")
    email_hash = str(user.get("email_hash") or "")
    rows = _select(
        "(event_key = ? OR payment_ref = ? OR event_key = ?) "
        "AND (user_id = ? OR (user_id IS NULL AND email_hash <> '' AND email_hash = ?))",
        (reference, reference, f"operator:{reference}", user_id, email_hash),
    )
    return _apply_rows(rows, user, now)


def recent_events(user_id: str, limit: int = 10) -> list[dict[str, Any]]:
    with db.transaction() as conn:
        rows = conn.execute(
            "SELECT * FROM mira_billing_events WHERE user_id = ? ORDER BY created_at DESC LIMIT ?",
            (user_id, max(1, min(50, int(limit)))),
        ).fetchall()
    return [dict(row) for row in rows]
