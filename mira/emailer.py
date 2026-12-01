"""Small, dependency-free email delivery for Mira.

AgentMail and Resend use their HTTPS APIs; SMTP uses the standard library. In
development with no provider configured, links print to the console instead of
being sent. Tokens and credentials are never written to logs.
"""
from __future__ import annotations

import json
import os
import smtplib
import ssl
from email.message import EmailMessage
from typing import Any, Mapping
from urllib import error as urlerror
from urllib import request as urlrequest

AGENTMAIL_URL = "https://api.agentmail.to/v0"
RESEND_URL = "https://api.resend.com/emails"


class EmailError(RuntimeError):
    """The configured provider could not deliver mail."""


def mask_email(value: str) -> str:
    email = str(value or "")
    if "@" not in email:
        return "a user"
    name, domain = email.split("@", 1)
    head = name[:2] if name else "u"
    return f"{head}***@{domain}"


def _env(*names: str, default: str = "") -> str:
    for name in names:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return default


def provider() -> str:
    return _env("MIRA_EMAIL_PROVIDER", "MIRA_MAIL_PROVIDER", default="").lower()


def configured() -> bool:
    selected = provider()
    if selected == "agentmail":
        return bool(_env("AGENTMAIL_API_KEY") and _env("MIRA_AGENTMAIL_INBOX", "AGENTMAIL_INBOX"))
    if selected == "resend":
        return bool(_env("RESEND_API_KEY", "MIRA_RESEND_API_KEY"))
    if selected == "smtp":
        return bool(_env("MIRA_SMTP_HOST", "SMTP_HOST"))
    return False


def _from_address() -> str:
    return _env("MIRA_EMAIL_FROM", "EMAIL_FROM", default="Mira <mira-worker@agentmail.to>")


def _post_json(url: str, headers: Mapping[str, str], body: Mapping[str, Any], timeout: float = 8.0) -> dict[str, Any]:
    payload = json.dumps(body, separators=(",", ":"), sort_keys=True).encode("utf-8")
    request = urlrequest.Request(url, data=payload, headers=dict(headers), method="POST")
    try:
        with urlrequest.urlopen(request, timeout=timeout) as response:
            raw = response.read()
    except urlerror.HTTPError as exc:
        raise EmailError(f"Email provider rejected the message (HTTP {exc.code}).") from exc
    except (urlerror.URLError, TimeoutError, OSError) as exc:
        raise EmailError("Email provider could not be reached.") from exc
    try:
        return json.loads(raw.decode("utf-8")) if raw else {}
    except (UnicodeDecodeError, ValueError):
        return {}


def send_email(to: str, subject: str, text: str, html: str | None = None) -> dict[str, Any]:
    recipient = str(to or "").strip()
    if "@" not in recipient:
        raise EmailError("A valid recipient email is required.")
    selected = provider()
    timeout = 8.0
    if selected == "agentmail" and configured():
        inbox = _env("MIRA_AGENTMAIL_INBOX", "AGENTMAIL_INBOX")
        _post_json(
            f"{AGENTMAIL_URL}/inboxes/{inbox}/messages/send",
            {
                "authorization": f"Bearer {_env('AGENTMAIL_API_KEY')}",
                "content-type": "application/json",
            },
            {
                "to": [recipient],
                "from": _from_address(),
                "subject": str(subject)[:180],
                "text": str(text)[:20_000],
                "html": str(html or "")[:40_000],
            },
            timeout,
        )
        return {"delivered": True, "provider": "agentmail"}
    if selected == "resend" and configured():
        _post_json(
            RESEND_URL,
            {
                "authorization": f"Bearer {_env('RESEND_API_KEY', 'MIRA_RESEND_API_KEY')}",
                "content-type": "application/json",
            },
            {
                "from": _from_address(),
                "to": [recipient],
                "subject": str(subject)[:180],
                "text": str(text)[:20_000],
                "html": str(html or "")[:40_000],
            },
            timeout,
        )
        return {"delivered": True, "provider": "resend"}
    if selected == "smtp" and configured():
        host = _env("MIRA_SMTP_HOST", "SMTP_HOST")
        port = int(_env("MIRA_SMTP_PORT", "SMTP_PORT", default="587") or 587)
        message = EmailMessage()
        message["From"] = _from_address()
        message["To"] = recipient
        message["Subject"] = str(subject)[:180]
        message.set_content(str(text)[:20_000])
        if html:
            message.add_alternative(str(html)[:40_000], subtype="html")
        context = ssl.create_default_context()
        try:
            with smtplib.SMTP(host, port, timeout=timeout) as client:
                if _env("MIRA_SMTP_STARTTLS", "SMTP_STARTTLS", default="true").lower() != "false":
                    client.starttls(context=context)
                username = _env("MIRA_SMTP_USERNAME", "SMTP_USERNAME")
                if username:
                    client.login(username, _env("MIRA_SMTP_PASSWORD", "SMTP_PASSWORD"))
                client.send_message(message)
        except (smtplib.SMTPException, OSError) as exc:
            raise EmailError("SMTP delivery failed.") from exc
        return {"delivered": True, "provider": "smtp"}
    is_production = os.environ.get("VERCEL", "").strip() == "1" or os.environ.get(
        "MIRA_APP_ENV", "development"
    ).strip().lower() == "production"
    if is_production:
        raise EmailError("Email delivery is not configured.")
    print(f"[mira:dev-email] to={mask_email(recipient)} subject={str(subject)[:80]!r}\n{text}")
    return {"delivered": False, "provider": "console", "dev": True, "text": text}


def send_magic_link(to: str, link: str) -> dict[str, Any]:
    text = (
        "Sign in to Mira\n\n"
        f"Open this one-time link within 30 minutes:\n{link}\n\n"
        "If you did not request this, you can ignore the message."
    )
    html = (
        "<p>Sign in to <strong>Mira</strong>.</p>"
        f'<p><a href="{link}">Open your one-time link</a> (valid for 30 minutes).</p>'
        "<p>If you did not request this, you can ignore the message.</p>"
    )
    return send_email(to, "Your Mira sign-in link", text, html)


def send_notification(to: str, title: str, body: str, link: str = "") -> dict[str, Any]:
    text = f"{title}\n\n{body}"
    if link:
        text += f"\n\n{link}"
    html = f"<p><strong>{title}</strong></p><p>{body}</p>"
    if link:
        html += f'<p><a href="{link}">Open Mira</a></p>'
    return send_email(to, title, text, html)
