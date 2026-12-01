"""Telegram, WhatsApp, and email bridges.

Inbound events are idempotent, wake a serverless execution pass immediately, and
reply through the same channel when a provider is configured. Every send is a
sensitive action, so Mira routes it through Grant before delivery.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from typing import Any, Callable, Mapping
from urllib import error as urlerror
from urllib import request as urlrequest
from urllib.parse import urlsplit

from . import accounts, clock, db, emailer, security, tasks

Transport = Callable[[str, str, Mapping[str, str], bytes | None, float], tuple[int, bytes]]


class ChannelError(RuntimeError):
    def __init__(self, message: str, code: str = "channel_error") -> None:
        super().__init__(message)
        self.code = code


_TRANSPORT: Transport | None = None


def set_transport(transport: Transport | None) -> None:
    """Tests inject a deterministic transport here."""
    global _TRANSPORT
    _TRANSPORT = transport


def _default_transport(
    method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float
) -> tuple[int, bytes]:
    request = urlrequest.Request(url, data=body, headers=dict(headers), method=method)
    try:
        with urlrequest.urlopen(request, timeout=timeout) as response:
            return int(getattr(response, "status", 0) or response.getcode()), response.read()
    except urlerror.HTTPError as exc:
        return int(getattr(exc, "code", 0) or 0), exc.read()
    except (urlerror.URLError, TimeoutError, OSError) as exc:
        raise ChannelError("The messaging provider could not be reached.", "unreachable") from exc


def _call(method: str, url: str, body: Mapping[str, Any] | None, headers: Mapping[str, str] | None = None) -> tuple[int, bytes]:
    payload = json.dumps(body, separators=(",", ":"), sort_keys=True).encode("utf-8") if body is not None else None
    merged = {"content-type": "application/json", "accept": "application/json"}
    if headers:
        merged.update({str(key): str(value) for key, value in headers.items()})
    caller = _TRANSPORT or _default_transport
    try:
        return caller(method, url, merged, payload, 6.0)
    except ChannelError:
        raise
    except Exception as exc:
        raise ChannelError("The messaging provider could not be reached.", "unreachable") from exc


def _env(*names: str, default: str = "") -> str:
    for name in names:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return default


def _is_production() -> bool:
    return os.environ.get("VERCEL", "").strip() == "1" or os.environ.get(
        "MIRA_APP_ENV", "development"
    ).strip().lower() == "production"


def channel_status() -> dict[str, bool]:
    return {
        "telegram": bool(_env("MIRA_TELEGRAM_BOT_TOKEN")),
        "whatsapp": bool(_env("MIRA_WHATSAPP_TOKEN") and _env("MIRA_WHATSAPP_PHONE_ID")),
        "email": emailer.configured(),
    }


# --------------------------------------------------------------------- signatures


def telegram_authorized(headers: Mapping[str, str]) -> bool:
    expected = _env("MIRA_TELEGRAM_WEBHOOK_SECRET")
    if not expected:
        return not _is_production()
    supplied = str(headers.get("x-telegram-bot-api-secret-token") or headers.get("X-Telegram-Bot-Api-Secret-Token") or "")
    return security.constant_time_eq(supplied, expected)


def whatsapp_verify_token() -> str:
    return _env("MIRA_WHATSAPP_VERIFY_TOKEN")


def whatsapp_signature_ok(raw_body: bytes, header: str) -> bool:
    secret = _env("MIRA_WHATSAPP_APP_SECRET")
    if not secret:
        return not _is_production()
    supplied = str(header or "")
    if not supplied.startswith("sha256="):
        return False
    digest = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return security.constant_time_eq(supplied[7:], digest)


def email_authorized(headers: Mapping[str, str], raw_body: bytes) -> bool:
    secret = _env("MIRA_EMAIL_WEBHOOK_SECRET")
    if not secret:
        return not _is_production()
    supplied = str(headers.get("x-mira-signature") or headers.get("X-Mira-Signature") or "")
    digest = base64.b64encode(hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).digest()).decode("ascii")
    if supplied.startswith("sha256="):
        supplied = supplied[7:]
    return security.constant_time_eq(supplied, digest)


# ------------------------------------------------------------------------- parsers


def parse_telegram(payload: Mapping[str, Any]) -> dict[str, Any] | None:
    message = (
        payload.get("message")
        or payload.get("edited_message")
        or payload.get("channel_post")
        or payload.get("business_message")
        or {}
    )
    if not isinstance(message, Mapping):
        return None
    chat = message.get("chat") if isinstance(message.get("chat"), Mapping) else {}
    sender = message.get("from") if isinstance(message.get("from"), Mapping) else {}
    text = message.get("text") or message.get("caption") or ""
    external_id = str(chat.get("id") or sender.get("id") or "").strip()
    if not external_id:
        return None
    event_key = str(payload.get("update_id") or security.sha256_hex(json.dumps(payload, sort_keys=True))[:24])
    name = str(sender.get("first_name") or chat.get("title") or chat.get("username") or "Friend")[:80]
    return {
        "channel": "telegram",
        "external_id": external_id,
        "external_hash": security.hash_value("telegram:" + external_id),
        "text": str(text)[:4000],
        "display_name": name,
        "email": "",
        "event_key": event_key,
    }


def parse_whatsapp(payload: Mapping[str, Any]) -> dict[str, Any] | None:
    entries = payload.get("entry")
    if not isinstance(entries, list) or not entries:
        return None
    for entry in entries:
        changes = entry.get("changes") if isinstance(entry, Mapping) else None
        if not isinstance(changes, list):
            continue
        for change in changes:
            value = change.get("value") if isinstance(change, Mapping) else None
            if not isinstance(value, Mapping):
                continue
            messages = value.get("messages")
            if not isinstance(messages, list) or not messages:
                continue
            message = messages[0]
            sender = str(message.get("from") or "").strip()
            if not sender:
                continue
            text = ""
            if isinstance(message.get("text"), Mapping):
                text = str(message["text"].get("body") or "")
            elif isinstance(message.get("button"), Mapping):
                text = str(message["button"].get("text") or "")
            contacts = value.get("contacts")
            name = "Friend"
            if isinstance(contacts, list) and contacts and isinstance(contacts[0], Mapping):
                profile = contacts[0].get("profile")
                if isinstance(profile, Mapping):
                    name = str(profile.get("name") or "Friend")[:80]
            return {
                "channel": "whatsapp",
                "external_id": sender,
                "external_hash": security.hash_value("whatsapp:" + sender),
                "text": text[:4000],
                "display_name": name,
                "email": "",
                "event_key": str(message.get("id") or security.sha256_hex(json.dumps(message, sort_keys=True))[:24]),
            }
    return None


def parse_email(payload: Mapping[str, Any]) -> dict[str, Any] | None:
    sender = str(payload.get("from") or payload.get("sender") or payload.get("email") or "").strip()
    if "@" not in sender:
        return None
    address = sender.split("<")[-1].strip(" >")
    text = str(payload.get("text") or payload.get("body") or payload.get("plain") or "")
    subject = str(payload.get("subject") or "")
    return {
        "channel": "email",
        "external_id": security.normalize_email(address),
        "external_hash": security.hash_value("email:" + security.normalize_email(address)),
        "text": (subject + "\n\n" + text).strip()[:4000],
        "display_name": security.normalize_email(address).split("@")[0][:80],
        "email": security.normalize_email(address),
        "event_key": str(payload.get("message_id") or payload.get("id") or security.sha256_hex(json.dumps(payload, sort_keys=True))[:24]),
    }


# -------------------------------------------------------------------------- users


def _link_identity(parsed: Mapping[str, Any]) -> dict[str, Any]:
    channel = str(parsed["channel"])
    external_hash = str(parsed["external_hash"])
    with db.transaction() as conn:
        link = conn.execute(
            "SELECT * FROM mira_channel_links WHERE channel = ? AND external_hash = ? LIMIT 1",
            (channel, external_hash),
        ).fetchone()
    if link:
        user = accounts.get_user(str(link["user_id"]))
        if user:
            return user
    email = str(parsed.get("email") or "")
    user = accounts.create_or_get_user(
        email,
        display_name=str(parsed.get("display_name") or "Friend"),
    )
    with db.transaction() as conn:
        existing = conn.execute(
            "SELECT id FROM mira_channel_links WHERE channel = ? AND external_hash = ? LIMIT 1",
            (channel, external_hash),
        ).fetchone()
        if not existing:
            conn.execute(
                "INSERT INTO mira_channel_links (id, user_id, channel, external_hash, channel_ref, created_at, verified_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    security.new_id("chn"),
                    user["id"],
                    channel,
                    external_hash,
                    str(parsed.get("external_id") or "")[:300],
                    clock.iso(),
                    clock.iso() if email else None,
                ),
            )
    if email:
        accounts.mark_email_verified(str(user["id"]))
        user = accounts.get_user(str(user["id"])) or user
    return user


def _seen(channel: str, event_key: str) -> bool:
    try:
        with db.transaction() as conn:
            inserted = conn.execute(
                "INSERT OR IGNORE INTO mira_inbound_events (id, channel, event_key, created_at) VALUES (?, ?, ?, ?)",
                (security.new_id("inb"), channel, str(event_key)[:120], clock.iso()),
            )
            return inserted.rowcount == 0
    except Exception:
        return False


# ------------------------------------------------------------------------ sending


def send_reply(channel: str, to: str, text: str) -> dict[str, Any]:
    channel = str(channel or "").strip().lower()
    text = security.scrub_text(text, limit=4000)
    if channel == "telegram":
        token = _env("MIRA_TELEGRAM_BOT_TOKEN")
        if not token:
            return {"delivered": False, "reason": "not_configured"}
        status, _ = _call(
            "POST",
            f"https://api.telegram.org/bot{token}/sendMessage",
            {"chat_id": str(to), "text": text, "disable_web_page_preview": True},
        )
        if status not in {200, 201}:
            raise ChannelError("Telegram rejected the reply.", "telegram_error")
        return {"delivered": True, "provider": "telegram"}
    if channel == "whatsapp":
        token = _env("MIRA_WHATSAPP_TOKEN")
        phone_id = _env("MIRA_WHATSAPP_PHONE_ID")
        if not (token and phone_id):
            return {"delivered": False, "reason": "not_configured"}
        status, _ = _call(
            "POST",
            f"https://graph.facebook.com/v20.0/{phone_id}/messages",
            {
                "messaging_product": "whatsapp",
                "to": str(to),
                "type": "text",
                "text": {"body": text[:3900]},
            },
            {"authorization": f"Bearer {token}"},
        )
        if status not in {200, 201}:
            raise ChannelError("WhatsApp rejected the reply.", "whatsapp_error")
        return {"delivered": True, "provider": "whatsapp"}
    if channel == "email":
        result = emailer.send_email(str(to), "Mira", text)
        return result
    return {"delivered": False, "reason": "unknown_channel"}


# ------------------------------------------------------------------------ inbound


def _brief_text(user: dict[str, Any]) -> str:
    from . import briefs

    brief = briefs.ensure_brief(user, now=None)
    summary = brief.get("summary", {})
    completed = int(summary.get("completed", 0))
    paused = int(summary.get("paused", 0))
    lines = [f"While you slept: {completed} task(s) completed."]
    if paused:
        lines.append(f"{paused} task(s) are in a safe hold and need a small decision.")
    upcoming = summary.get("upcoming") or []
    if upcoming:
        lines.append("Next up:")
        for item in upcoming[:3]:
            lines.append(f"• {item.get('label')} — {item.get('due')}")
    lines.append("Open Mira to see the full brief.")
    return "\n".join(lines)


def _welcome_text(user: dict[str, Any]) -> str:
    tier = str(user.get("tier") or "free").title()
    return (
        f"Hi — I'm Mira. Your {tier} companion is awake in the cloud.\n\n"
        "Try:\n"
        "• Send any https:// link and I'll watch it for changes.\n"
        "• Send a reply you want me to hold and I'll ask Grant before sending.\n"
        "• /brief for what happened while you were away.\n"
        "• /pause or /resume to control your worker."
    )


def handle_inbound(parsed: Mapping[str, Any]) -> dict[str, Any]:
    channel = str(parsed.get("channel") or "")
    event_key = str(parsed.get("event_key") or "")
    if _seen(channel, event_key):
        return {"duplicate": True, "reply": "", "user_id": ""}
    user = _link_identity(parsed)
    user_id = str(user.get("id") or "")
    text = str(parsed.get("text") or "").strip()
    lowered = text.lower()
    reply = ""
    if lowered.startswith("/brief") or lowered in {"brief", "morning brief"}:
        reply = _brief_text(user)
    elif lowered.startswith("/pause"):
        for task in tasks.list_tasks(user_id):
            if task["status"] == "active":
                tasks.pause_task(task["id"], user_id)
        reply = "Paused. Nothing will run until you say /resume."
    elif lowered.startswith("/resume"):
        resumed = 0
        for task in tasks.list_tasks(user_id):
            if task["status"] in {"paused_safe_hold", "paused_user"}:
                tasks.resume_task(task["id"], user_id)
                resumed += 1
        reply = f"Resumed {resumed} task(s)." if resumed else "Nothing was paused."
    elif lowered.startswith("/help") or lowered.startswith("/start") or not text:
        reply = _welcome_text(user)
    elif "https://" in text:
        url = next((part for part in text.split() if part.startswith("https://")), "")
        try:
            task = tasks.create_task(user, "price_watch", {"url": url, "label": urlsplit(url).netloc or "Watched page"})
            from . import worker

            result = worker.run_task_once(str(task["id"]), source="event")
            reply = result.get("summary") or "Watching that page. I'll tell you when it changes."
        except tasks.TaskError as exc:
            reply = str(exc)
    else:
        try:
            existing = next(
                (task for task in tasks.list_tasks(user_id) if task["template"] == "auto_reply"),
                None,
            )
            if existing:
                task = existing
                tasks.update_task(
                    task["id"],
                    payload_json=json.dumps(
                        {"channel": channel, "message": text, "to": str(parsed.get("external_id") or "")},
                        separators=(",", ":"),
                        sort_keys=True,
                    ),
                )
            else:
                task = tasks.create_task(
                    user,
                    "auto_reply",
                    {"channel": channel, "message": text, "to": str(parsed.get("external_id") or "")},
                )
            from . import worker

            result = worker.run_task_once(str(task["id"]), source="event")
            if result.get("status") == "awaiting_approval":
                reply = (
                    "I drafted that reply and asked Grant for one quiet approval. "
                    "Nothing is sent until you approve."
                )
                if result.get("approval_url"):
                    reply += f"\nApprove: {result['approval_url']}"
            else:
                reply = result.get("summary") or "Working on it."
        except tasks.TaskError as exc:
            reply = str(exc)
    delivered: dict[str, Any] = {"delivered": False, "reason": "no_reply"}
    if reply:
        try:
            delivered = send_reply(channel, str(parsed.get("external_id") or ""), reply)
        except ChannelError as exc:
            delivered = {"delivered": False, "reason": exc.code}
    return {
        "duplicate": False,
        "user_id": user_id,
        "reply": reply,
        "delivery": delivered,
    }
