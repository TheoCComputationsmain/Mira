"""Mira's commercial contract: four tiers, quotas, and scheduling windows.

This module is dependency-free on purpose. The pricing page, API guards, worker
scheduler, referral rewards, and tests all read the same numbers.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from . import clock


@dataclass(frozen=True)
class Tier:
    id: str
    name: str
    monthly_inr: int
    monthly_usd: int
    daily_execution_seconds: int | None
    min_interval_minutes: int
    max_active_tasks: int
    concurrent_workers: int
    persistent_memory: bool
    channels: tuple[str, ...]
    grant_rewind: bool
    grant_escrow: bool
    api_access: bool
    priority_compute: bool
    badge: str
    positioning: str
    features: tuple[str, ...]


TIERS: dict[str, Tier] = {
    "free": Tier(
        id="free",
        name="Free",
        monthly_inr=0,
        monthly_usd=0,
        daily_execution_seconds=2 * 60 * 60,
        min_interval_minutes=60,
        max_active_tasks=3,
        concurrent_workers=1,
        persistent_memory=False,
        channels=("web", "email"),
        grant_rewind=False,
        grant_escrow=False,
        api_access=False,
        priority_compute=False,
        badge="Forever free",
        positioning="One calm companion, awake for two hours of real work each day.",
        features=(
            "1 always-on digital companion",
            "Up to 2 hours/day of device-off cloud execution",
            "Max 3 active background tasks",
            "Daily Morning Brief + 1-tap proof card",
            "Grant approval protection on sensitive actions",
        ),
    ),
    "plus": Tier(
        id="plus",
        name="Plus",
        monthly_inr=299,
        monthly_usd=15,
        daily_execution_seconds=None,
        min_interval_minutes=60,
        max_active_tasks=15,
        concurrent_workers=1,
        persistent_memory=True,
        channels=("web", "email", "telegram", "whatsapp"),
        grant_rewind=False,
        grant_escrow=False,
        api_access=False,
        priority_compute=False,
        badge="Most popular",
        positioning="24/7 continuous work that never sleeps when your phone does.",
        features=(
            "24/7 continuous cloud execution",
            "Up to 15 concurrent background tasks",
            "Persistent long-term memory across devices",
            "Telegram, WhatsApp & Email triggers",
            "Every 60-minute scheduling window",
        ),
    ),
    "pro": Tier(
        id="pro",
        name="Pro",
        monthly_inr=999,
        monthly_usd=39,
        daily_execution_seconds=None,
        min_interval_minutes=15,
        max_active_tasks=30,
        concurrent_workers=3,
        persistent_memory=True,
        channels=("web", "email", "telegram", "whatsapp", "bridge"),
        grant_rewind=True,
        grant_escrow=False,
        api_access=False,
        priority_compute=False,
        badge="For specialists",
        positioning="Three specialized workers, a local-to-cloud bridge, and Ctrl+Z.",
        features=(
            "3 specialized concurrent digital workers",
            "Every 15-minute scheduling window",
            "Local-to-cloud device bridge",
            "Grant Ctrl+Z Rewind rules",
            "Persistent memory + 30 active tasks",
        ),
    ),
    "max": Tier(
        id="max",
        name="Max",
        monthly_inr=3_499,
        monthly_usd=149,
        daily_execution_seconds=None,
        min_interval_minutes=5,
        max_active_tasks=100,
        concurrent_workers=10,
        persistent_memory=True,
        channels=("web", "email", "telegram", "whatsapp", "bridge", "api"),
        grant_rewind=True,
        grant_escrow=True,
        api_access=True,
        priority_compute=True,
        badge="Full workforce",
        positioning="Ten collaborating workers with escrow, delegation, and API access.",
        features=(
            "10 concurrent 24/7 digital workers",
            "Every 5-minute scheduling window",
            "Multi-worker Grant Atomic Escrow & Scoped Delegation",
            "API / Webhook access",
            "Priority compute",
        ),
    ),
}

ORDER: tuple[str, ...] = ("free", "plus", "pro", "max")
RANK = {name: index for index, name in enumerate(ORDER)}
REFERRAL_REWARDS: dict[int, str] = {20: "plus", 50: "pro", 100: "max"}


def tier(name: str) -> Tier:
    return TIERS.get(str(name or "").strip().lower(), TIERS["free"])


def higher(left: str, right: str) -> str:
    return left if RANK.get(str(left).lower(), 0) >= RANK.get(str(right).lower(), 0) else str(right).lower()


def is_paid(name: str) -> bool:
    return tier(name).id != "free"


def effective_tier(stored_tier: str, tier_expires_at: str | None, now=None) -> str:
    """Expired paid access falls back to Free; unexpired rewards stay intact."""
    selected = tier(stored_tier)
    if selected.id == "free":
        return "free"
    expires = clock.parse(tier_expires_at)
    if expires is None:
        return selected.id
    if expires <= clock.as_utc(now):
        return "free"
    return selected.id


def limits(name: str) -> dict[str, Any]:
    selected = tier(name)
    return {
        "tier": selected.id,
        "name": selected.name,
        "monthly_inr": selected.monthly_inr,
        "monthly_usd": selected.monthly_usd,
        "daily_execution_seconds": selected.daily_execution_seconds,
        "daily_execution_hours": (
            None if selected.daily_execution_seconds is None else selected.daily_execution_seconds / 3600
        ),
        "min_interval_minutes": selected.min_interval_minutes,
        "max_active_tasks": selected.max_active_tasks,
        "concurrent_workers": selected.concurrent_workers,
        "persistent_memory": selected.persistent_memory,
        "channels": list(selected.channels),
        "grant_rewind": selected.grant_rewind,
        "grant_escrow": selected.grant_escrow,
        "api_access": selected.api_access,
        "priority_compute": selected.priority_compute,
        "features": list(selected.features),
        "positioning": selected.positioning,
        "badge": selected.badge,
    }


def all_plans() -> list[dict[str, Any]]:
    return [limits(name) for name in ORDER]


def schedule_note(name: str) -> str:
    selected = tier(name)
    if selected.daily_execution_seconds is not None:
        return "Every 60 minutes inside a 2-hour daily execution window"
    return f"Every {selected.min_interval_minutes} minutes, 24/7"


def clamp_schedule(name: str, requested_minutes: int | str | None) -> int:
    selected = tier(name)
    try:
        requested = int(requested_minutes or selected.min_interval_minutes)
    except (TypeError, ValueError):
        requested = selected.min_interval_minutes
    return max(selected.min_interval_minutes, requested)


def quota_snapshot(
    name: str,
    *,
    active_tasks: int,
    seconds_used_today: int,
) -> dict[str, Any]:
    selected = tier(name)
    budget = selected.daily_execution_seconds
    remaining = None if budget is None else max(0, int(budget) - int(seconds_used_today))
    task_room = max(0, selected.max_active_tasks - int(active_tasks))
    allowed = task_room > 0 and (remaining is None or remaining > 0)
    if task_room <= 0:
        reason = f"{selected.name} allows {selected.max_active_tasks} active tasks."
    elif remaining is not None and remaining <= 0:
        reason = "Today's free execution window is complete."
    else:
        reason = ""
    return {
        "tier": selected.id,
        "tier_name": selected.name,
        "allowed": allowed,
        "reason": reason,
        "active_tasks": int(active_tasks),
        "max_active_tasks": selected.max_active_tasks,
        "task_room": task_room,
        "seconds_used_today": int(seconds_used_today),
        "daily_execution_seconds": budget,
        "remaining_seconds": remaining,
    }


def allows_interval(name: str, minutes: int) -> bool:
    return int(minutes) >= tier(name).min_interval_minutes
