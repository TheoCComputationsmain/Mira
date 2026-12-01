"""Time helpers shared by Mira's scheduler, quota ledger, and UI.

Every timestamp Mira stores is an ISO-8601 UTC string ending in ``Z``. That
keeps SQLite and Neon Postgres byte-for-byte comparable and makes the daily
execution ledger deterministic across regions.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def as_utc(value: datetime | None = None) -> datetime:
    moment = value or utcnow()
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def iso(value: datetime | None = None) -> str:
    return as_utc(value).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def day_key(value: datetime | None = None) -> str:
    return as_utc(value).strftime("%Y-%m-%d")


def plus_minutes(minutes: int | float, value: datetime | None = None) -> str:
    return iso(as_utc(value) + timedelta(minutes=max(0, float(minutes))))


def plus_days(days: int | float, value: datetime | None = None) -> str:
    return iso(as_utc(value) + timedelta(days=max(0, float(days))))


def plus_seconds(seconds: int | float, value: datetime | None = None) -> str:
    return iso(as_utc(value) + timedelta(seconds=max(0, float(seconds))))


def next_utc_midnight(value: datetime | None = None, *, offset_minutes: int = 5) -> str:
    """First safe scheduling window after the current UTC day ends."""
    moment = as_utc(value)
    tomorrow = date.fromisoformat(day_key(moment)) + timedelta(days=1)
    return iso(datetime.combine(tomorrow, time(0, 0), tzinfo=timezone.utc) + timedelta(minutes=offset_minutes))


def is_past(value: str | None, now: datetime | None = None) -> bool:
    parsed = parse(value)
    return bool(parsed and parsed <= as_utc(now))


def max_iso(*values: str | None) -> str:
    parsed = [item for item in (parse(value) for value in values) if item is not None]
    return iso(max(parsed)) if parsed else iso()


def human_relative(value: str | None, now: datetime | None = None) -> str:
    parsed = parse(value)
    if parsed is None:
        return "not scheduled"
    delta = (parsed - as_utc(now)).total_seconds()
    if abs(delta) < 60:
        return "in a moment" if delta >= 0 else "just now"
    minutes = int(abs(delta) // 60)
    if minutes < 60:
        return f"in {minutes} min" if delta >= 0 else f"{minutes} min ago"
    hours = minutes // 60
    if hours < 24:
        return f"in {hours} hr" if delta >= 0 else f"{hours} hr ago"
    days = hours // 24
    return f"in {days} d" if delta >= 0 else f"{days} d ago"
