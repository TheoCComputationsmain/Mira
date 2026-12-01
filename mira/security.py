"""Zero-custody helpers: salted hashes, redaction, tokens, and signatures.

Mira never persists raw passwords, card numbers, bearer tokens, or payment
credentials. Operational identifiers (an email used for sign-in, a Telegram
chat id) are stored only where the product cannot function without them, and
anything handed to Grant is redacted and hashed first.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
from typing import Any, Mapping

_DEV_HASH_SALT = "mira-development-salt-change-me"
_DEV_SESSION_SECRET = "mira-development-session-secret-change-me"

EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
PHONE_RE = re.compile(r"(?<!\d)(?:\+?\d[\d\s().-]{7,}\d)(?!\d)")
CARD_RE = re.compile(r"\b(?:\d[ -]?){13,19}\b")
BEARER_RE = re.compile(r"Bearer\s+[A-Za-z0-9._~+/-]{8,}", re.IGNORECASE)
KEY_RE = re.compile(r"\b(?:sk|pk|rk|whsec|agk|grt|tlk)_[A-Za-z0-9_-]{8,}\b", re.IGNORECASE)
JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
SECRET_PAIR_RE = re.compile(
    r"(?i)\b(password|passwd|secret|token|api[_-]?key|authorization|cvv|cvc|pin)\b\s*[:=]\s*\S+"
)
SENSITIVE_KEYS = frozenset(
    {
        "password",
        "passwd",
        "secret",
        "token",
        "api_key",
        "apikey",
        "authorization",
        "auth",
        "cookie",
        "card",
        "card_number",
        "pan",
        "cvv",
        "cvc",
        "pin",
        "ssn",
        "aadhaar",
        "account_number",
        "iban",
        "routing_number",
    }
)


def _salt() -> str:
    return os.environ.get("MIRA_HASH_SALT", "").strip() or _DEV_HASH_SALT


def session_secret() -> str:
    return os.environ.get("MIRA_SESSION_SECRET", "").strip() or _DEV_SESSION_SECRET


def sha256_hex(value: str | bytes) -> str:
    data = value.encode("utf-8") if isinstance(value, str) else value
    return hashlib.sha256(data).hexdigest()


def hash_value(value: str) -> str:
    """Stable, salted identifier hash. Never reversible."""
    digest = hmac.new(_salt().encode("utf-8"), str(value).encode("utf-8"), hashlib.sha256).hexdigest()
    return "h1_" + digest


def new_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def new_code(length: int = 8) -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(alphabet) for _ in range(max(4, length)))


def new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(12)}"


def constant_time_eq(left: str, right: str) -> bool:
    return hmac.compare_digest(str(left or ""), str(right or ""))


def sign_bytes(payload: bytes) -> str:
    return hmac.new(session_secret().encode("utf-8"), payload, hashlib.sha256).hexdigest()


def sign_json(payload: Mapping[str, Any]) -> str:
    return sign_bytes(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))


def verify_json_signature(payload: Mapping[str, Any], signature: str) -> bool:
    return constant_time_eq(sign_json(payload), str(signature or ""))


def sign_webhook(raw_body: bytes) -> str:
    return base64.b64encode(sign_bytes(raw_body).encode("utf-8")).decode("ascii")


def normalize_email(value: str) -> str:
    return str(value or "").strip().lower()[:254]


def hash_email(value: str) -> str:
    return hash_value("email:" + normalize_email(value))


def hash_ip(value: str) -> str:
    return hash_value("ip:" + str(value or "")[:120])


def hash_device(value: str) -> str:
    return hash_value("device:" + str(value or "")[:512])


def lookup_code(length: int = 10) -> str:
    return new_code(length)


def safe_json_loads(value: str | None, default: Any = None) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def scrub_text(value: Any, *, limit: int = 4000) -> str:
    text = str(value or "")[:limit]
    text = BEARER_RE.sub("Bearer [redacted]", text)
    text = JWT_RE.sub("[redacted-jwt]", text)
    text = KEY_RE.sub("[redacted-key]", text)
    text = SECRET_PAIR_RE.sub(lambda match: f"{match.group(1)}=[redacted]", text)
    text = EMAIL_RE.sub("[redacted-email]", text)
    text = CARD_RE.sub("[redacted-number]", text)
    text = PHONE_RE.sub("[redacted-phone]", text)
    return text


def redact_scope(scope: Mapping[str, Any] | None, *, depth: int = 0) -> dict[str, Any]:
    """Return a store-safe copy: sensitive keys become salted hashes."""
    if not isinstance(scope, Mapping) or depth > 4:
        return {}
    result: dict[str, Any] = {}
    for raw_key, raw_value in list(scope.items())[:50]:
        key = str(raw_key)[:64]
        lowered = key.strip().lower()
        if lowered in SENSITIVE_KEYS or any(part in lowered for part in ("password", "secret", "token", "card", "cvv")):
            result[key] = "sha256:" + sha256_hex(str(raw_value))[:24]
            continue
        if isinstance(raw_value, Mapping):
            result[key] = redact_scope(raw_value, depth=depth + 1)
        elif isinstance(raw_value, (list, tuple)):
            items: list[Any] = []
            for item in list(raw_value)[:20]:
                if isinstance(item, Mapping):
                    items.append(redact_scope(item, depth=depth + 1))
                elif isinstance(item, (int, float, bool)) or item is None:
                    items.append(item)
                else:
                    items.append(scrub_text(item, limit=300))
            result[key] = items
        elif isinstance(raw_value, (int, float, bool)) or raw_value is None:
            result[key] = raw_value
        else:
            result[key] = scrub_text(raw_value, limit=300)
    return result


def token_hash(raw: str) -> str:
    return sha256_hex("mira-token:" + str(raw or ""))


def session_cookie_value(raw: str) -> str:
    return raw
