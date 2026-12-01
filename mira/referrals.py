"""Anti-fraud referral engine with 20 / 50 / 100 milestone rewards.

A referral is *pending* until the invitee verifies a unique email and device,
then completes at least one real background task. Only then does it count toward
the milestone ladder, and each milestone applies exactly once.
"""
from __future__ import annotations

from typing import Any

from . import accounts, clock, db, plans, security


def ensure_code(user_id: str, now=None) -> str:
    user = accounts.get_user(user_id)
    if not user:
        raise ValueError("Unknown user.")
    existing = str(user.get("referral_code") or "")
    if existing:
        return existing
    for _ in range(12):
        code = security.new_code(8)
        with db.transaction() as conn:
            clash = conn.execute(
                "SELECT id FROM mira_users WHERE referral_code = ? LIMIT 1", (code,)
            ).fetchone()
            if clash:
                continue
            conn.execute(
                "UPDATE mira_users SET referral_code = ?, updated_at = ? WHERE id = ?",
                (code, clock.iso(now), user_id),
            )
        return code
    raise RuntimeError("Could not allocate a referral code.")


def get_referrer_by_code(code: str) -> dict[str, Any] | None:
    normalized = str(code or "").strip().upper()
    if not normalized:
        return None
    with db.transaction() as conn:
        row = conn.execute(
            "SELECT * FROM mira_users WHERE referral_code = ? LIMIT 1", (normalized,)
        ).fetchone()
    return dict(row) if row else None


def referral_link(code: str, base_url: str) -> str:
    return f"{str(base_url or '').rstrip('/')}/r/{str(code or '').strip()}"


def record_referral(code: str, invitee: dict[str, Any], now=None) -> dict[str, Any] | None:
    """Attach a new user to a referrer, rejecting self/duplicate identities."""
    referrer = get_referrer_by_code(code)
    invitee_id = str(invitee.get("id") or "")
    if not referrer or not invitee_id or referrer["id"] == invitee_id:
        return None
    email_hash = str(invitee.get("email_hash") or "")
    device_hash = str(invitee.get("device_hash") or "")
    with db.transaction() as conn:
        existing = conn.execute(
            "SELECT * FROM mira_referrals WHERE invitee_user_id = ? LIMIT 1", (invitee_id,)
        ).fetchone()
        if existing:
            return dict(existing)
        if email_hash:
            clash = conn.execute(
                "SELECT id FROM mira_referrals WHERE invitee_email_hash = ? LIMIT 1", (email_hash,)
            ).fetchone()
            if clash:
                return None
        if device_hash:
            clash = conn.execute(
                "SELECT id FROM mira_referrals WHERE device_hash = ? LIMIT 1", (device_hash,)
            ).fetchone()
            if clash:
                return None
        if email_hash and email_hash == str(referrer.get("email_hash") or ""):
            return None
        if device_hash and device_hash == str(referrer.get("device_hash") or ""):
            return None
        referral_id = security.new_id("ref")
        conn.execute(
            """
            INSERT INTO mira_referrals (
                id, referrer_user_id, invitee_user_id, code, invitee_email_hash,
                device_hash, status, reason, verified_task_id, created_at, verified_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'pending', '', NULL, ?, NULL)
            """,
            (
                referral_id,
                referrer["id"],
                invitee_id,
                str(code).strip().upper(),
                email_hash or None,
                device_hash or None,
                clock.iso(now),
            ),
        )
        conn.execute(
            "UPDATE mira_users SET referred_by = ?, updated_at = ? WHERE id = ?",
            (str(code).strip().upper(), clock.iso(now), invitee_id),
        )
    accounts.audit(invitee_id, "referral.attached", {"referrer": referrer["id"]})
    with db.transaction() as conn:
        row = conn.execute("SELECT * FROM mira_referrals WHERE id = ?", (referral_id,)).fetchone()
    return dict(row) if row else None


def _has_real_background_run(invitee_id: str, task_id: str | None = None) -> bool:
    sql = (
        "SELECT COUNT(*) AS total FROM mira_task_runs WHERE user_id = ? "
        "AND status = 'succeeded' AND source IN ('cron', 'event', 'webhook')"
    )
    params: list[Any] = [invitee_id]
    if task_id:
        sql += " AND task_id = ?"
        params.append(task_id)
    with db.transaction() as conn:
        row = conn.execute(sql, tuple(params)).fetchone()
    return int(row["total"] if row else 0) > 0


def verify_on_first_task(invitee_id: str, task_id: str, source: str = "cron", now=None) -> bool:
    """Promote a pending referral after a verified, real background task."""
    if source == "manual":
        return False
    invitee = accounts.get_user(invitee_id)
    if not invitee or not invitee.get("email_verified_at") or not invitee.get("device_hash"):
        return False
    if not _has_real_background_run(invitee_id, task_id):
        return False
    moment = clock.iso(now)
    with db.transaction() as conn:
        pending = conn.execute(
            "SELECT * FROM mira_referrals WHERE invitee_user_id = ? AND status = 'pending' LIMIT 1",
            (invitee_id,),
        ).fetchone()
        if not pending:
            return False
        updated = conn.execute(
            "UPDATE mira_referrals SET status = 'verified', verified_task_id = ?, verified_at = ?, reason = '' "
            "WHERE id = ? AND status = 'pending'",
            (task_id, moment, pending["id"]),
        )
        if updated.rowcount != 1:
            return False
        referrer_id = str(pending["referrer_user_id"])
    accounts.audit(invitee_id, "referral.verified", {"task_id": task_id})
    evaluate_milestones(referrer_id, now=now)
    return True


def verified_count(user_id: str) -> int:
    with db.transaction() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS total FROM mira_referrals WHERE referrer_user_id = ? AND status = 'verified'",
            (user_id,),
        ).fetchone()
    return int(row["total"] if row else 0)


def evaluate_milestones(user_id: str, now=None) -> list[dict[str, Any]]:
    """Grant each reached milestone exactly once and stack +30 days."""
    count = verified_count(user_id)
    granted: list[dict[str, Any]] = []
    for milestone in sorted(plans.REFERRAL_REWARDS):
        reward_tier = plans.REFERRAL_REWARDS[milestone]
        if count < milestone:
            continue
        milestone_id = security.new_id("mil")
        moment = clock.iso(now)
        with db.transaction() as conn:
            inserted = conn.execute(
                """
                INSERT OR IGNORE INTO mira_referral_milestones (
                    id, user_id, milestone, reward_tier, granted_at, expires_at,
                    verified_count, applied
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (milestone_id, user_id, milestone, reward_tier, moment, moment, count),
            )
            if inserted.rowcount != 1:
                continue
        actual_tier = accounts.set_tier(
            user_id, reward_tier, source=f"referral:{milestone}", days=30, now=now
        )
        user = accounts.get_user(user_id) or {}
        expiry = str(user.get("tier_expires_at") or clock.plus_days(30, now))
        with db.transaction() as conn:
            conn.execute(
                "UPDATE mira_referral_milestones SET reward_tier = ?, expires_at = ?, applied = 1 WHERE id = ?",
                (actual_tier, expiry, milestone_id),
            )
        accounts.audit(user_id, "referral.milestone", {"milestone": milestone, "tier": actual_tier})
        granted.append(
            {
                "milestone": milestone,
                "reward_tier": reward_tier,
                "actual_tier": actual_tier,
                "expires_at": expiry,
            }
        )
    return granted


def milestone_rows(user_id: str) -> list[dict[str, Any]]:
    with db.transaction() as conn:
        rows = conn.execute(
            "SELECT * FROM mira_referral_milestones WHERE user_id = ? ORDER BY milestone ASC",
            (user_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def progress(user_id: str, base_url: str = "") -> dict[str, Any]:
    code = ensure_code(user_id)
    count = verified_count(user_id)
    with db.transaction() as conn:
        pending = conn.execute(
            "SELECT COUNT(*) AS total FROM mira_referrals WHERE referrer_user_id = ? AND status = 'pending'",
            (user_id,),
        ).fetchone()
    next_milestone = next((m for m in sorted(plans.REFERRAL_REWARDS) if count < m), None)
    rewards = []
    for milestone in sorted(plans.REFERRAL_REWARDS):
        rewards.append(
            {
                "milestone": milestone,
                "tier": plans.REFERRAL_REWARDS[milestone],
                "tier_name": plans.tier(plans.REFERRAL_REWARDS[milestone]).name,
                "reached": count >= milestone,
                "remaining": max(0, milestone - count),
            }
        )
    return {
        "code": code,
        "link": referral_link(code, base_url),
        "verified": count,
        "pending": int(pending["total"] if pending else 0),
        "next_milestone": next_milestone,
        "next_remaining": max(0, next_milestone - count) if next_milestone else 0,
        "rewards": rewards,
        "granted": milestone_rows(user_id),
    }
