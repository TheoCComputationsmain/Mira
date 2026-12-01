"""Users, passwordless sessions, and the daily execution ledger."""
from __future__ import annotations

import json
from typing import Any

from . import clock, db, plans, security


def _row(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    return dict(value)


def normalize_email(value: str) -> str:
    return security.normalize_email(value)


def get_user(user_id: str) -> dict[str, Any] | None:
    if not user_id:
        return None
    with db.transaction() as conn:
        row = conn.execute("SELECT * FROM mira_users WHERE id = ?", (user_id,)).fetchone()
    return _row(row)


def get_user_by_email(email: str) -> dict[str, Any] | None:
    normalized = normalize_email(email)
    if not normalized:
        return None
    with db.transaction() as conn:
        row = conn.execute(
            "SELECT * FROM mira_users WHERE email_hash = ?", (security.hash_email(normalized),)
        ).fetchone()
    return _row(row)


def create_or_get_user(
    email: str = "",
    *,
    display_name: str = "",
    device_hash: str = "",
    timezone_name: str = "UTC",
    now=None,
) -> dict[str, Any]:
    now = now or clock.utcnow()
    moment = clock.iso(now)
    normalized = normalize_email(email)
    existing = get_user_by_email(normalized) if normalized else None
    if existing:
        with db.transaction() as conn:
            conn.execute(
                "UPDATE mira_users SET last_seen_at = ?, updated_at = ?, "
                "display_name = COALESCE(NULLIF(?, ''), display_name), "
                "device_hash = COALESCE(NULLIF(device_hash, ''), ?) WHERE id = ?",
                (moment, moment, display_name, device_hash, existing["id"]),
            )
        return get_user(existing["id"]) or existing
    user_id = security.new_id("usr")
    email_hash = security.hash_email(normalized) if normalized else None
    if device_hash:
        with db.transaction() as conn:
            clash = conn.execute(
                "SELECT id FROM mira_users WHERE device_hash = ? AND email_hash IS NULL LIMIT 1",
                (device_hash,),
            ).fetchone()
        if clash:
            return get_user(clash["id"]) or {}
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO mira_users (
                id, email, email_hash, display_name, timezone, tier, tier_source,
                tier_expires_at, referral_code, referred_by, email_verified_at,
                device_hash, last_seen_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'free', 'free', NULL, NULL, '', NULL, ?, ?, ?, ?)
            """,
            (
                user_id,
                normalized or None,
                email_hash,
                display_name or (normalized.split("@")[0] if normalized else "Friend"),
                timezone_name or "UTC",
                device_hash,
                moment,
                moment,
                moment,
            ),
        )
    return get_user(user_id) or {}


def touch_user(user_id: str, now=None) -> None:
    moment = clock.iso(now)
    with db.transaction() as conn:
        conn.execute("UPDATE mira_users SET last_seen_at = ?, updated_at = ? WHERE id = ?", (moment, moment, user_id))


def mark_email_verified(user_id: str, now=None) -> None:
    moment = clock.iso(now)
    with db.transaction() as conn:
        conn.execute(
            "UPDATE mira_users SET email_verified_at = COALESCE(email_verified_at, ?), updated_at = ? WHERE id = ?",
            (moment, moment, user_id),
        )


def set_device_hash(user_id: str, device_hash: str, now=None) -> None:
    if not device_hash:
        return
    moment = clock.iso(now)
    with db.transaction() as conn:
        conn.execute(
            "UPDATE mira_users SET device_hash = ?, updated_at = ? WHERE id = ?",
            (device_hash, moment, user_id),
        )


def set_tier(
    user_id: str,
    tier_name: str,
    *,
    source: str = "cashfree",
    days: int = 31,
    now=None,
) -> str:
    """Promote a user. Never downgrades a higher active tier."""
    moment = now or clock.utcnow()
    user = get_user(user_id)
    if not user:
        raise ValueError("Unknown user.")
    current = plans.effective_tier(str(user.get("tier") or "free"), user.get("tier_expires_at"), moment)
    target = plans.higher(current, tier_name)
    expires = clock.parse(user.get("tier_expires_at"))
    base = max(clock.as_utc(moment), expires) if expires else clock.as_utc(moment)
    expiry = clock.plus_days(days, base)
    with db.transaction() as conn:
        conn.execute(
            "UPDATE mira_users SET tier = ?, tier_source = ?, tier_expires_at = ?, updated_at = ? WHERE id = ?",
            (target, source, expiry, clock.iso(moment), user_id),
        )
    return target


def refresh_tier(user: dict[str, Any] | None, now=None) -> dict[str, Any] | None:
    if not user:
        return None
    effective = plans.effective_tier(str(user.get("tier") or "free"), user.get("tier_expires_at"), now)
    if effective != str(user.get("tier") or "free"):
        with db.transaction() as conn:
            conn.execute(
                "UPDATE mira_users SET tier = ?, tier_source = 'expired', updated_at = ? WHERE id = ?",
                (effective, clock.iso(now), user["id"]),
            )
        user = dict(user)
        user["tier"] = effective
        user["tier_source"] = "expired"
    user["effective_tier"] = effective
    return user


def create_auth_token(
    user_id: str,
    purpose: str = "magic",
    *,
    ttl_minutes: int = 30,
    digits: int = 0,
    now=None,
) -> str:
    now = now or clock.utcnow()
    if digits:
        raw = "".join(security.secrets.choice("0123456789") for _ in range(max(4, digits)))
    else:
        raw = security.new_token(24)
    token_id = security.new_id("tok")
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO mira_auth_tokens (id, user_id, token_hash, purpose, created_at, expires_at, used_at) "
            "VALUES (?, ?, ?, ?, ?, ?, NULL)",
            (
                token_id,
                user_id,
                security.token_hash(raw),
                purpose,
                clock.iso(now),
                clock.plus_minutes(ttl_minutes, now),
            ),
        )
    return raw


def consume_auth_token(raw: str, purpose: str = "magic", now=None) -> str | None:
    if not raw:
        return None
    moment = clock.iso(now)
    with db.transaction() as conn:
        row = conn.execute(
            "SELECT * FROM mira_auth_tokens WHERE token_hash = ? AND purpose = ? AND used_at IS NULL "
            "AND expires_at >= ? LIMIT 1",
            (security.token_hash(raw), purpose, moment),
        ).fetchone()
        if not row:
            return None
        updated = conn.execute(
            "UPDATE mira_auth_tokens SET used_at = ? WHERE id = ? AND used_at IS NULL",
            (moment, row["id"]),
        )
        if updated.rowcount != 1:
            return None
        return str(row["user_id"])


def create_session(
    user_id: str,
    *,
    device_hash: str = "",
    days: int | None = None,
    now=None,
) -> str:
    import os

    now = now or clock.utcnow()
    ttl_days = days if days is not None else max(1, min(365, int(os.environ.get("MIRA_SESSION_DAYS", "30"))))
    raw = security.new_token(32)
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO mira_sessions (id, user_id, token_hash, device_hash, created_at, expires_at, revoked_at) "
            "VALUES (?, ?, ?, ?, ?, ?, NULL)",
            (
                security.new_id("ses"),
                user_id,
                security.token_hash(raw),
                device_hash,
                clock.iso(now),
                clock.plus_days(ttl_days, now),
            ),
        )
    return raw


def user_for_session(raw: str, now=None) -> dict[str, Any] | None:
    if not raw:
        return None
    moment = clock.iso(now)
    with db.transaction() as conn:
        row = conn.execute(
            "SELECT s.user_id FROM mira_sessions s WHERE s.token_hash = ? AND s.revoked_at IS NULL "
            "AND s.expires_at >= ? LIMIT 1",
            (security.token_hash(raw), moment),
        ).fetchone()
        if not row:
            return None
        user = conn.execute("SELECT * FROM mira_users WHERE id = ?", (row["user_id"],)).fetchone()
    return refresh_tier(_row(user), now)


def revoke_session(raw: str, now=None) -> None:
    if not raw:
        return
    with db.transaction() as conn:
        conn.execute(
            "UPDATE mira_sessions SET revoked_at = ? WHERE token_hash = ? AND revoked_at IS NULL",
            (clock.iso(now), security.token_hash(raw)),
        )


def audit(user_id: str | None, action: str, detail: Any = "") -> None:
    payload = json.dumps(detail, separators=(",", ":"), sort_keys=True) if not isinstance(detail, str) else detail
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO mira_audit_log (id, user_id, action, detail_hash, created_at) VALUES (?, ?, ?, ?, ?)",
            (
                security.new_id("aud"),
                user_id or "",
                str(action)[:80],
                security.hash_value(security.scrub_text(payload, limit=600)),
                clock.iso(),
            ),
        )


# --------------------------------------------------------------------------- ledger


def ledger_today(user_id: str, now=None) -> dict[str, Any]:
    day = clock.day_key(now)
    with db.transaction() as conn:
        row = conn.execute(
            "SELECT * FROM mira_execution_ledger WHERE user_id = ? AND day = ?", (user_id, day)
        ).fetchone()
    if not row:
        return {"user_id": user_id, "day": day, "seconds_used": 0, "runs": 0}
    data = dict(row)
    data["seconds_used"] = int(data.get("seconds_used") or 0)
    data["runs"] = int(data.get("runs") or 0)
    return data


def record_execution(user_id: str, seconds: float, now=None) -> None:
    day = clock.day_key(now)
    increment = max(1, int(round(seconds)))
    moment = clock.iso(now)
    with db.transaction() as conn:
        updated = conn.execute(
            "UPDATE mira_execution_ledger SET seconds_used = seconds_used + ?, runs = runs + 1, updated_at = ? "
            "WHERE user_id = ? AND day = ?",
            (increment, moment, user_id, day),
        )
        if updated.rowcount == 0:
            conn.execute(
                "INSERT INTO mira_execution_ledger (user_id, day, seconds_used, runs, updated_at) "
                "VALUES (?, ?, ?, 1, ?)",
                (user_id, day, increment, moment),
            )


def active_task_count(user_id: str) -> int:
    with db.transaction() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS total FROM mira_tasks WHERE user_id = ? AND status IN ('active', 'paused_safe_hold')",
            (user_id,),
        ).fetchone()
    return int(row["total"] if row else 0)


def quota_for(user: dict[str, Any], now=None) -> dict[str, Any]:
    tier_name = plans.effective_tier(str(user.get("tier") or "free"), user.get("tier_expires_at"), now)
    ledger = ledger_today(str(user.get("id") or ""), now)
    return plans.quota_snapshot(
        tier_name,
        active_tasks=active_task_count(str(user.get("id") or "")),
        seconds_used_today=int(ledger.get("seconds_used") or 0),
    )
