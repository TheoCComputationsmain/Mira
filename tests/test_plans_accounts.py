from __future__ import annotations

import pytest

from mira import accounts, clock, plans, tasks, worker


def test_four_tier_contract():
    assert [item["tier"] for item in plans.all_plans()] == ["free", "plus", "pro", "max"]
    assert plans.tier("free").monthly_inr == 0
    assert plans.tier("plus").monthly_inr == 299 and plans.tier("plus").monthly_usd == 15
    assert plans.tier("pro").monthly_inr == 999 and plans.tier("pro").monthly_usd == 39
    assert plans.tier("max").monthly_inr == 3499 and plans.tier("max").monthly_usd == 149
    assert plans.tier("free").daily_execution_seconds == 2 * 60 * 60
    assert plans.tier("plus").daily_execution_seconds is None
    assert plans.tier("free").max_active_tasks == 3
    assert plans.tier("plus").max_active_tasks == 15
    assert plans.tier("pro").concurrent_workers == 3
    assert plans.tier("max").concurrent_workers == 10
    assert plans.REFERRAL_REWARDS == {20: "plus", 50: "pro", 100: "max"}


def test_schedule_windows_per_tier():
    assert plans.clamp_schedule("free", 1) == 60
    assert plans.clamp_schedule("plus", 5) == 60
    assert plans.clamp_schedule("pro", 5) == 15
    assert plans.clamp_schedule("max", 5) == 5
    assert plans.clamp_schedule("max", 999) == 999
    assert "60 minutes" in plans.schedule_note("free")
    assert "5 minutes" in plans.schedule_note("max")


def test_free_quota_is_a_two_hour_daily_budget():
    allowed = plans.quota_snapshot("free", active_tasks=0, seconds_used_today=100)
    assert allowed["allowed"] is True
    assert allowed["remaining_seconds"] == 7200 - 100
    spent = plans.quota_snapshot("free", active_tasks=0, seconds_used_today=7200)
    assert spent["allowed"] is False
    assert "window" in spent["reason"].lower()
    full = plans.quota_snapshot("free", active_tasks=3, seconds_used_today=0)
    assert full["allowed"] is False
    unlimited = plans.quota_snapshot("plus", active_tasks=0, seconds_used_today=10**9)
    assert unlimited["allowed"] is True
    assert unlimited["remaining_seconds"] is None


def test_expired_paid_access_falls_back_to_free():
    now = clock.utcnow()
    assert plans.effective_tier("plus", clock.plus_days(-1, now), now) == "free"
    assert plans.effective_tier("max", clock.plus_days(10, now), now) == "max"
    assert plans.effective_tier("plus", None, now) == "plus"


def test_set_tier_never_downgrades(make_user):
    user = make_user("upgrade@example.com")
    assert accounts.set_tier(user["id"], "pro") == "pro"
    assert accounts.set_tier(user["id"], "plus") == "pro"
    assert accounts.get_user(user["id"])["tier"] == "pro"
    refreshed = accounts.refresh_tier(accounts.get_user(user["id"]))
    assert refreshed["effective_tier"] == "pro"


def test_sessions_and_execution_ledger(make_user):
    user = make_user("session@example.com")
    raw = accounts.create_session(user["id"], device_hash="device-hash")
    session_user = accounts.user_for_session(raw)
    assert session_user and session_user["id"] == user["id"]
    assert accounts.user_for_session("not-a-session") is None
    accounts.record_execution(user["id"], 1.2)
    accounts.record_execution(user["id"], 2.0)
    ledger = accounts.ledger_today(user["id"])
    assert ledger["seconds_used"] >= 2
    assert ledger["runs"] == 2


def test_free_task_limit(make_user, make_task):
    user = make_user("limit@example.com")
    for index in range(3):
        make_task(user, "bills_deadline", {"items": []})
    with pytest.raises(tasks.TaskError) as failure:
        make_task(user, "bills_deadline", {"items": []})
    assert failure.value.code == "quota"


def test_each_tier_allows_its_task_limit(make_user):
    expected = {"free": 3, "plus": 15, "pro": 30, "max": 100}
    for tier_name, limit in expected.items():
        user = make_user(f"{tier_name}@example.com", f"device-{tier_name}")
        if tier_name != "free":
            accounts.set_tier(user["id"], tier_name)
            user = accounts.get_user(user["id"])
        for _ in range(limit):
            tasks.create_task(user, "bills_deadline", {"items": []})
        with pytest.raises(tasks.TaskError) as failure:
            tasks.create_task(user, "bills_deadline", {"items": []})
        assert failure.value.code == "quota", tier_name


def test_quota_blocks_execution_after_daily_budget(make_user, make_task):
    user = make_user("spent@example.com")
    task = make_task(user)
    accounts.record_execution(user["id"], 7200)
    result = worker.execute_task(task, now=clock.utcnow())
    assert result["status"] == "quota"
    refreshed = tasks.get_task(task["id"], user["id"])
    assert refreshed["next_run_at"] > clock.iso()
