"""Grant approval client used for every sensitive Mira action.

Mira asks Grant for one human checkpoint before it sends, buys, publishes, or
rewinds. If Grant cannot answer, Mira never guesses: the caller receives
``GrantUnavailable`` and the task moves to ``paused_safe_hold``.
"""
from __future__ import annotations

import json
import os
from typing import Any, Callable, Mapping
from urllib import error as urlerror
from urllib import request as urlrequest
from urllib.parse import urljoin

from . import security

Transport = Callable[[str, str, Mapping[str, str], bytes | None, float], tuple[int, bytes]]

DEFAULT_BASE_URL = "https://grant-approve.vercel.app"
APPROVAL_WORKSPACE = "mira"


class GrantError(RuntimeError):
    """Base class for safe, displayable Grant failures."""


class GrantUnavailable(GrantError):
    """Network, timeout, 5xx, or malformed response. Never guess past this."""


class GrantRejected(GrantError):
    """Grant refused the request itself (bad payload, auth, or rate limit)."""


class GrantUncertain(GrantError):
    """Grant answered but the receipt could not be verified."""


def base_url() -> str:
    return (os.environ.get("MIRA_GRANT_BASE_URL", "").strip() or DEFAULT_BASE_URL).rstrip("/")


def _timeout() -> float:
    try:
        return max(1.0, min(20.0, float(os.environ.get("MIRA_GRANT_TIMEOUT_SECONDS", "5"))))
    except (TypeError, ValueError):
        return 5.0


def _headers() -> dict[str, str]:
    headers = {
        "content-type": "application/json",
        "accept": "application/json",
        "user-agent": "Mira/1.0 (+https://mira-worker.vercel.app)",
    }
    token = os.environ.get("MIRA_GRANT_TOKEN", "").strip()
    if token:
        headers["authorization"] = f"Bearer {token}"
    return headers


def _default_transport(
    method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float
) -> tuple[int, bytes]:
    request = urlrequest.Request(url, data=body, headers=dict(headers), method=method)
    try:
        with urlrequest.urlopen(request, timeout=timeout) as response:
            return int(getattr(response, "status", 0) or response.getcode()), response.read()
    except urlerror.HTTPError as exc:
        try:
            payload = exc.read()
        except Exception:
            payload = b""
        return int(getattr(exc, "code", 0) or 0), payload
    except (urlerror.URLError, TimeoutError, OSError) as exc:
        raise GrantUnavailable("Grant could not be reached.") from exc


def _call(
    method: str,
    path: str,
    *,
    body: Mapping[str, Any] | None = None,
    headers: Mapping[str, str] | None = None,
    transport: Transport | None = None,
) -> dict[str, Any]:
    url = f"{base_url()}{path}"
    merged = _headers()
    if headers:
        merged.update({str(key): str(value) for key, value in headers.items()})
    payload = (
        json.dumps(body, separators=(",", ":"), sort_keys=True).encode("utf-8")
        if body is not None
        else None
    )
    caller = transport or _default_transport
    try:
        status, raw = caller(method, url, merged, payload, _timeout())
    except GrantError:
        raise
    except Exception as exc:  # transport injection should not crash the worker
        raise GrantUnavailable("Grant could not be reached.") from exc
    if status in {401, 403}:
        raise GrantRejected("Grant rejected Mira's credentials.")
    if status == 429:
        raise GrantRejected("Grant is rate limiting Mira. Try again shortly.")
    if status >= 500 or status == 0:
        raise GrantUnavailable(f"Grant is temporarily unavailable (HTTP {status}).")
    if status not in {200, 201, 202}:
        raise GrantRejected(f"Grant rejected the approval request (HTTP {status}).")
    if not raw:
        raise GrantUnavailable("Grant returned an empty response.")
    try:
        decoded = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise GrantUnavailable("Grant returned an invalid response.") from exc
    if not isinstance(decoded, dict):
        raise GrantUnavailable("Grant returned an invalid response.")
    return decoded


def _absolute(url: str) -> str:
    candidate = str(url or "").strip()
    if not candidate:
        return ""
    if candidate.startswith("https://"):
        return candidate
    if candidate.startswith("/"):
        return alternative_base() + candidate
    return ""


def alternative_base() -> str:
    return (os.environ.get("MIRA_GRANT_PUBLIC_BASE_URL", "").strip() or base_url()).rstrip("/")


def request_approval(
    *,
    user_id: str,
    task_id: str,
    run_id: str,
    idempotency_key: str,
    agent: str,
    action: str,
    summary: str,
    scope: Mapping[str, Any] | None = None,
    ttl_minutes: int = 30,
    transport: Transport | None = None,
) -> dict[str, Any]:
    redacted = security.redact_scope(scope or {})
    body = {
        "agent": str(agent or "Mira")[:120],
        "action": str(action or "sensitive_action")[:120],
        "summary": security.scrub_text(summary, limit=500) or "Mira needs approval.",
        "scope": redacted,
        "workspace": APPROVAL_WORKSPACE,
        "owner_user_id": "mira_" + security.hash_value(user_id)[3:15],
        "channel": "mira",
        "ttl_minutes": max(1, min(10_080, int(ttl_minutes or 30))),
    }
    decoded = _call(
        "POST",
        "/v1/approvals",
        body=body,
        headers={"idempotency-key": str(idempotency_key)[:120]},
        transport=transport,
    )
    request_id = str(decoded.get("request_id") or decoded.get("id") or "").strip()
    if not request_id:
        raise GrantUnavailable("Grant did not return an approval id.")
    status = str(decoded.get("status") or "pending").lower()
    return {
        "request_id": request_id,
        "status": status,
        "approval_url": _absolute(str(decoded.get("approval_url") or "")),
        "receipt_url": _absolute(str(decoded.get("receipt_url") or "")) or f"{alternative_base()}/receipt/{request_id}",
        "expires_at": str(decoded.get("expires_at") or ""),
        "scope_hash": str(decoded.get("scope_hash") or ""),
        "message": str(decoded.get("message") or ""),
        "raw_status": status,
    }


def get_approval(request_id: str, *, transport: Transport | None = None) -> dict[str, Any]:
    request_id = str(request_id or "").strip()
    if not request_id:
        raise GrantRejected("A Grant request id is required.")
    decoded = _call("GET", f"/v1/approvals/{request_id}", transport=transport)
    return {
        "request_id": str(decoded.get("request_id") or decoded.get("id") or request_id),
        "status": str(decoded.get("status") or "").lower(),
        "decision": str(decoded.get("decision") or "").lower(),
        "decision_at": str(decoded.get("decision_at") or ""),
        "expires_at": str(decoded.get("expires_at") or ""),
        "scope_hash": str(decoded.get("scope_hash") or ""),
        "approval_url": _absolute(str(decoded.get("approval_url") or "")),
        "receipt_url": _absolute(str(decoded.get("receipt_url") or "")) or f"{alternative_base()}/receipt/{request_id}",
        "signed_receipt": str(decoded.get("signed_receipt") or ""),
        "receipt_verified": bool(decoded.get("receipt_verified")),
        "receipt": decoded.get("receipt") if isinstance(decoded.get("receipt"), dict) else {},
        "permission": decoded.get("permission") if isinstance(decoded.get("permission"), dict) else {},
    }


def decision_of(status_body: Mapping[str, Any]) -> str:
    """Return ``approved``, ``rejected``, ``pending``, or ``expired``."""
    status = str(status_body.get("status") or "").lower()
    decision = str(status_body.get("decision") or "").lower()
    if status in {"approved", "decided"} and decision in {"approve", "always", "auto_rule", "approved"}:
        return "approved"
    if status in {"cancelled", "rejected", "declined"} or decision in {"reject", "declined"}:
        return "rejected"
    if status in {"expired", "timed_out"}:
        return "expired"
    return "pending"


def verify_receipt(signed_receipt: str, *, request_id: str = "", transport: Transport | None = None) -> dict[str, Any]:
    decoded = _call(
        "POST",
        "/v1/receipts/verify",
        body={"signed_receipt": str(signed_receipt)[:8000], "request_id": str(request_id)[:120]},
        transport=transport,
    )
    return decoded
