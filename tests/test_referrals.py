from __future__ import annotations

from mira import accounts, clock, db, referrals, security


def _record_run(user_id: str, task_id: str) -> None:
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO mira_task_runs (id, task_id, user_id, slot, idempotency_key, "
            "status, summary, detail_json, grant_request_id, source, started_at, finished_at, duration_ms) "
            "VALUES (?, ?, ?, ?, ?, 'succeeded', 'real work', '{}', NULL, 'cron', ?, ?, 12)",
            (
                security.new_id("run"),
                task_id,
                user_id,
                clock.iso(),
                security.sha256_hex(f"{user_id}:{task_id}"),
                clock.iso(),
                clock.iso(),
            ),
        )


def _base_url() -> str:
    return "https://mira.test"


def test_referral_requires_unique_verified_identity_and_real_task(make_user):
    referrer = make_user("referrer@example.com", "referrer-device")
    code = referrals.ensure_code(referrer["id"])

    invitee = accounts.create_or_get_user("friend@example.com")
    referral = referrals.record_referral(code, invitee)
    assert referral and referral["status"] == "pending"

    task_id = "tsk_referral_gate"
    _record_run(invitee["id"], task_id)
    assert referrals.verify_on_first_task(invitee["id"], task_id, "cron") is False

    accounts.mark_email_verified(invitee["id"])
    assert referrals.verify_on_first_task(invitee["id"], task_id, "cron") is False

    accounts.set_device_hash(invitee["id"], security.hash_device("friend-device"))
    assert referrals.verify_on_first_task(invitee["id"], task_id, "manual") is False
    assert referrals.verify_on_first_task(invitee["id"], task_id, "cron") is True
    assert referrals.verify_on_first_task(invitee["id"], task_id, "cron") is False
    assert referrals.verified_count(referrer["id"]) == 1


def test_self_and_duplicate_identities_are_rejected(make_user):
    referrer = make_user("owner@example.com", "owner-device")
    code = referrals.ensure_code(referrer["id"])
    assert referrals.record_referral(code, referrer) is None

    first = make_user("first@example.com", "shared-device")
    assert referrals.record_referral(code, first) is not None
    again = referrals.record_referral(code, first)
    assert again is not None and again["invitee_user_id"] == first["id"]

    second = make_user("second@example.com", "shared-device")
    assert referrals.record_referral(code, second) is None


def test_milestones_20_50_100_unlock_once(make_user):
    referrer = make_user("ladder@example.com", "ladder-device")
    code = referrals.ensure_code(referrer["id"])
    assert referrals.referral_link(code, _base_url()) == f"https://mira.test/r/{code}"

    unlocked: dict[int, str] = {}
    for index in range(1, 101):
        user = accounts.create_or_get_user(f"ladder{index}@example.com")
        accounts.mark_email_verified(user["id"])
        accounts.set_device_hash(user["id"], security.hash_device(f"ladder-friend-{index}"))
        user = accounts.get_user(user["id"]) or user
        assert referrals.record_referral(code, user) is not None
        task_id = f"tsk_ladder_{index}"
        _record_run(user["id"], task_id)
        assert referrals.verify_on_first_task(user["id"], task_id, "cron") is True
        if index in {20, 50, 100}:
            rows = referrals.milestone_rows(referrer["id"])
            unlocked = {int(row["milestone"]): str(row["reward_tier"]) for row in rows}
            expected_tier = {20: "plus", 50: "pro", 100: "max"}[index]
            assert rows[-1]["milestone"] == index
            assert accounts.get_user(referrer["id"])["tier"] == expected_tier

    assert unlocked == {20: "plus", 50: "pro", 100: "max"}
    # Re-evaluating never grants or extends the same milestone twice.
    assert referrals.evaluate_milestones(referrer["id"]) == []
    assert len(referrals.milestone_rows(referrer["id"])) == 3

    progress = referrals.progress(referrer["id"], _base_url())
    assert progress["verified"] == 100
    assert progress["next_milestone"] is None
    assert all(item["reached"] for item in progress["rewards"])
    assert progress["link"].endswith(f"/r/{code}")


def test_referral_codes_are_unique_and_stable(make_user):
    first = make_user("code-one@example.com", "code-device-one")
    second = make_user("code-two@example.com", "code-device-two")
    first_code = referrals.ensure_code(first["id"])
    second_code = referrals.ensure_code(second["id"])
    assert first_code != second_code
    assert referrals.ensure_code(first["id"]) == first_code
    assert referrals.get_referrer_by_code(first_code.lower())["id"] == first["id"]
    assert referrals.get_referrer_by_code("NOPE0000") is None
