"""Web Push subscriptions plus an in-app notification inbox.

Real Web Push uses VAPID through ``pywebpush`` when it is installed and the keys
are configured. Without keys, or on a host that cannot reach the push service,
Mira keeps the notification in the inbox and optionally forwards it to a
configured webhook. Nothing about a failed push is retried in a loop.
"""
from __future__ import annotations

import json
import os
from typing import Any, Mapping
from urllib import error as urlerror
from urllib import request as urlrequest

from . import clock, db, security


def public_key() -> str:
    return os.environ.get("MIRA_VAPID_PUBLIC_KEY", "").strip()


def _private_key() -> str:
    return os.environ.get("MIRA_VAPID_PRIVATE_KEY", "").strip()


def _subject() -> str:
    return os.environ.get("MIRA_VAPID_SUBJECT", "mailto:hello@mira-worker.vercel.app").strip()


def register_subscription(user_id: str, subscription: Mapping[str, Any], now=None) -> dict[str, Any]:
    endpoint = str(subscription.get("endpoint") or "").strip()
    keys = subscription.get("keys")
    if not endpoint.startswith("https://") or not isinstance(keys, Mapping):
        raise ValueError("Invalid push subscription.")
    p256dh = str(keys.get("p256dh") or "").strip()
    auth = str(keys.get("auth") or "").strip()
    if not p256dh or not auth:
        raise ValueError("Invalid push subscription keys.")
    endpoint_hash = security.hash_value(endpoint)
    moment = clock.iso(now)
    payload = json.dumps(
        {"endpoint": endpoint, "keys": {"p256dh": p256dh, "auth": auth}},
        separators=(",", ":"),
        sort_keys=True,
    )
    with db.transaction() as conn:
        existing = conn.execute(
            "SELECT id FROM mira_push_subscriptions WHERE endpoint_hash = ?", (endpoint_hash,)
        ).fetchone()
        if existing:
            conn.execute(
                "UPDATE mira_push_subscriptions SET user_id = ?, subscription_json = ?, last_seen_at = ? WHERE id = ?",
                (user_id, payload, moment, existing["id"]),
            )
        else:
            conn.execute(
                "INSERT INTO mira_push_subscriptions "
                "(id, user_id, endpoint_hash, subscription_json, created_at, last_seen_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (security.new_id("push"), user_id, endpoint_hash, payload, moment, moment),
            )
    return {"subscribed": True}


def _send_pywebpush(subscription: Mapping[str, Any], payload: Mapping[str, Any]) -> bool:
    if not (_private_key() and public_key()):
        return False
    try:
        from pywebpush import webpush  # type: ignore
    except ImportError:
        return False
    try:
        webpush(
            subscription_info=dict(subscription),
            data=json.dumps(payload, separators=(",", ":")),
            vapid_private_key=_private_key(),
            vapid_claims={"sub": _subject()},
            timeout=5,
        )
        return True
    except Exception:
        return False


def _send_webhook(user_id: str, title: str, body: str, url: str) -> None:
    hook = os.environ.get("MIRA_PUSH_WEBHOOK_URL", "").strip()
    if not hook.startswith("https://"):
        return
    data = json.dumps({"user_id": user_id, "title": title, "body": body, "url": url}).encode("utf-8")
    request = urlrequest.Request(
        hook,
        data=data,
        headers={"content-type": "application/json", "user-agent": "Mira/1.0"},
        method="POST",
    )
    try:
        with urlrequest.urlopen(request, timeout=5):
            return
    except (urlerror.URLError, TimeoutError, OSError):
        return


def send_push(user_id: str, title: str, body: str, url: str = "/") -> dict[str, int]:
    with db.transaction() as conn:
        rows = conn.execute(
            "SELECT * FROM mira_push_subscriptions WHERE user_id = ?", (user_id,)
        ).fetchall()
    delivered = 0
    removed = 0
    for row in rows:
        subscription = security.safe_json_loads(row["subscription_json"], {})
        if not isinstance(subscription, dict):
            continue
        if _send_pywebpush(subscription, {"title": title, "body": body, "url": url}):
            delivered += 1
    if delivered == 0 and rows:
        _send_webhook(user_id, title, body, url)
    return {"delivered": delivered, "removed": removed, "subscriptions": len(rows)}


def notify(user_id: str, kind: str, title: str, body: str = "", url: str = "/", now=None) -> dict[str, Any]:
    notification_id = security.new_id("ntf")
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO mira_notifications (id, user_id, kind, title, body, url, created_at, read_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, NULL)",
            (notification_id, user_id, str(kind)[:40], str(title)[:160], str(body)[:800], str(url)[:300], clock.iso(now)),
        )
    push = send_push(user_id, str(title)[:160], str(body)[:400], url)
    return {"id": notification_id, "push": push}


def list_notifications(user_id: str, limit: int = 20) -> list[dict[str, Any]]:
    with db.transaction() as conn:
        rows = conn.execute(
            "SELECT * FROM mira_notifications WHERE user_id = ? ORDER BY created_at DESC LIMIT ?",
            (user_id, max(1, min(100, int(limit)))),
        ).fetchall()
    return [dict(row) for row in rows]


def mark_read(user_id: str, notification_id: str = "", now=None) -> None:
    with db.transaction() as conn:
        if notification_id:
            conn.execute(
                "UPDATE mira_notifications SET read_at = ? WHERE id = ? AND user_id = ?",
                (clock.iso(now), notification_id, user_id),
            )
        else:
            conn.execute(
                "UPDATE mira_notifications SET read_at = ? WHERE user_id = ? AND read_at IS NULL",
                (clock.iso(now), user_id),
            )
