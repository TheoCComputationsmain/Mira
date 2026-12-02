"""Mira — a calm, always-on digital worker on free serverless infrastructure.

Mira wakes from Telegram, WhatsApp, email, or a cron tick, executes one bounded
batch of work in the cloud while the user's device is off, asks Grant before any
sensitive action, and exits. Anything uncertain becomes ``paused_safe_hold``.
"""
from __future__ import annotations

import html
import json
import os
import re
import threading
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any, Mapping
from urllib.parse import quote, urlsplit

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from starlette.exceptions import HTTPException as StarletteHTTPException

from mira import (
    accounts,
    billing,
    briefs,
    cashfree,
    channels,
    clock,
    db,
    emailer,
    plans,
    push,
    referrals,
    security,
    tasks,
    templates,
    worker,
)

APP_ENV = os.environ.get("MIRA_APP_ENV", "development").strip().lower()
IS_PRODUCTION = APP_ENV == "production" or os.environ.get("VERCEL", "").strip() == "1"
PUBLIC_BASE_URL = os.environ.get("MIRA_PUBLIC_BASE_URL", "").rstrip("/")
SESSION_COOKIE = "mira_session"
DEVICE_COOKIE = "mira_device"
REF_COOKIE = "mira_ref"
MAX_REQUEST_BYTES = 64 * 1024
VERSION = "1.0.0"
RATE_LIMIT_PER_MIN = max(1, min(600, int(os.environ.get("MIRA_RATE_LIMIT_PER_MIN", "60"))))
SIGNIN_PASSCODE = os.environ.get("MIRA_SIGNIN_PASSCODE", "").strip()
OPERATOR_SECRET = os.environ.get("MIRA_OPERATOR_SECRET", "").strip()
TICK_LIMIT = max(1, min(200, int(os.environ.get("MIRA_TICK_LIMIT", "25"))))
TICK_BUDGET_SECONDS = max(2.0, min(120.0, float(os.environ.get("MIRA_TICK_BUDGET_SECONDS", "45"))))
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[A-Za-z]{2,24}$")


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.require_production_store()
    db.ensure_schema()
    yield


app = FastAPI(
    title="Mira",
    version=VERSION,
    description="A calm, always-on digital worker. Device-off execution, Grant-protected.",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

_ERROR_CODES = {
    400: "bad_request",
    401: "unauthorized",
    402: "payment_required",
    403: "forbidden",
    404: "not_found",
    409: "conflict",
    413: "payload_too_large",
    422: "validation_error",
    429: "rate_limited",
    500: "internal_error",
    503: "unavailable",
}


# --------------------------------------------------------------------------- http


def error_response(status_code: int, detail: Any, request_id: str = "") -> JSONResponse:
    body: dict[str, Any] = {
        "error": _ERROR_CODES.get(status_code, "request_failed"),
        "detail": detail if isinstance(detail, (str, dict, list)) else str(detail),
        "status": status_code,
    }
    if request_id:
        body["request_id"] = request_id[:40]
    return JSONResponse(status_code=status_code, content=body, headers={"cache-control": "no-store"})


@app.middleware("http")
async def polish_headers(request: Request, call_next):
    request_id = request.headers.get("x-request-id") or uuid.uuid4().hex[:12]
    if request.method in {"POST", "PUT", "PATCH"}:
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > MAX_REQUEST_BYTES:
            response = error_response(413, "Payload exceeds 64 KiB.", request_id)
            response.headers["x-mira-request-id"] = request_id
            return response
        if not declared:
            body = await request.body()
            if len(body) > MAX_REQUEST_BYTES:
                response = error_response(413, "Payload exceeds 64 KiB.", request_id)
                response.headers["x-mira-request-id"] = request_id
                return response
        origin = request.headers.get("origin", "")
        if origin:
            expected = request.headers.get("host", "")
            if urlsplit(origin).netloc != expected:
                response = error_response(403, "Cross-origin form submission refused.", request_id)
                response.headers["x-mira-request-id"] = request_id
                return response
    response = await call_next(request)
    response.headers["x-mira-request-id"] = request_id
    response.headers["x-content-type-options"] = "nosniff"
    response.headers["referrer-policy"] = "strict-origin-when-cross-origin"
    response.headers["permissions-policy"] = "camera=(), microphone=(), geolocation=()"
    if "cache-control" not in response.headers:
        response.headers["cache-control"] = "no-store"
    response.headers["content-security-policy"] = (
        "default-src 'self'; style-src 'self' 'unsafe-inline'; "
        "script-src 'self' 'unsafe-inline'; img-src 'self' data:; "
        "connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
    )
    return response


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    response = error_response(int(exc.status_code), exc.detail, request.headers.get("x-request-id", ""))
    for key, value in dict(getattr(exc, "headers", None) or {}).items():
        if key.lower() in {"www-authenticate", "retry-after"}:
            response.headers[key] = value
    return response


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    safe = []
    for item in exc.errors():
        location = [str(part) for part in item.get("loc", ()) if str(part) != "body"][:6]
        safe.append(
            {
                "loc": location,
                "msg": str(item.get("msg", "Invalid value."))[:240],
                "type": str(item.get("type", "value_error"))[:80],
            }
        )
    return error_response(422, {"errors": safe[:24]}, request.headers.get("x-request-id", ""))


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    return error_response(
        500,
        "An internal error occurred. No request details are included.",
        request.headers.get("x-request-id", ""),
    )


# ------------------------------------------------------------------------- helpers

_RATE: dict[str, list[float]] = {}
_RATE_LOCK = threading.Lock()


def rate_allowed(key: str, limit: int | None = None, window: float = 60.0) -> bool:
    bound = RATE_LIMIT_PER_MIN if limit is None else max(1, limit)
    now = time.monotonic()
    with _RATE_LOCK:
        bucket = [stamp for stamp in _RATE.get(key, []) if now - stamp < window]
        if len(bucket) >= bound:
            _RATE[key] = bucket
            return False
        bucket.append(now)
        _RATE[key] = bucket
        if len(_RATE) > 4096:
            for stale in [name for name, stamps in _RATE.items() if not stamps or now - stamps[-1] > window]:
                _RATE.pop(stale, None)
    return True


def client_key(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    host = forwarded or (request.client.host if request.client else "") or "unknown"
    return security.hash_ip(host)


def base_url(request: Request) -> str:
    return PUBLIC_BASE_URL or str(request.base_url).rstrip("/")


def current_user(request: Request) -> dict[str, Any] | None:
    return accounts.user_for_session(request.cookies.get(SESSION_COOKIE, ""))


def require_user(request: Request) -> dict[str, Any]:
    user = current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Sign in to continue.")
    return user


def require_html_user(request: Request) -> dict[str, Any] | None:
    return current_user(request)


def set_session_cookie(response: Response, raw: str) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        raw,
        max_age=max(1, min(365, int(os.environ.get("MIRA_SESSION_DAYS", "30")))) * 24 * 60 * 60,
        httponly=True,
        secure=IS_PRODUCTION,
        samesite="lax",
        path="/",
    )


def ensure_device_cookie(request: Request, response: Response) -> str:
    raw = request.cookies.get(DEVICE_COOKIE, "")
    if not raw or len(raw) < 12:
        raw = security.new_token(18)
        response.set_cookie(
            DEVICE_COOKIE,
            raw,
            max_age=400 * 24 * 60 * 60,
            httponly=True,
            secure=IS_PRODUCTION,
            samesite="lax",
            path="/",
        )
    return raw


def pending_approval_count(task_id: str) -> int:
    with db.transaction() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS total FROM mira_approvals WHERE task_id = ? "
            "AND status IN ('pending', 'executing', 'uncertain')",
            (task_id,),
        ).fetchone()
    return int(row["total"] if row else 0)


async def request_data(request: Request) -> dict[str, Any]:
    content_type = request.headers.get("content-type", "").lower()
    if "application/json" in content_type:
        try:
            body = await request.json()
        except ValueError:
            return {}
        return body if isinstance(body, dict) else {}
    form = await request.form()
    return {key: form.get(key) for key in form}


def wants_json(request: Request) -> bool:
    content_type = request.headers.get("content-type", "").lower()
    return "application/json" in content_type or "application/json" in request.headers.get("accept", "")


# -------------------------------------------------------------------------- pages


@app.get("/", response_class=HTMLResponse)
async def home(request: Request) -> HTMLResponse:
    user = current_user(request)
    if user:
        brief = briefs.ensure_brief(user, base_url=base_url(request))
        return HTMLResponse(
            templates.brief_screen(
                user,
                brief,
                notifications=push.list_notifications(str(user["id"]), 5),
                query=request.url.query,
            ),
            headers={"cache-control": "no-store"},
        )
    return HTMLResponse(templates.landing_screen(message=templates.notice(request.url.query)))


@app.get("/console", response_class=HTMLResponse)
async def console(request: Request) -> Response:
    user = current_user(request)
    if not user:
        return RedirectResponse("/signin", status_code=303)
    return HTMLResponse(
        templates.console_screen(
            user,
            tasks.list_tasks(str(user["id"])),
            channels=channels.channel_status(),
            query=request.url.query,
        ),
        headers={"cache-control": "no-store"},
    )


@app.get("/pricing", response_class=HTMLResponse)
async def pricing(request: Request) -> HTMLResponse:
    user = current_user(request)
    tier_name = "free"
    history: list[dict[str, Any]] = []
    if user:
        tier_name = plans.effective_tier(str(user.get("tier") or "free"), user.get("tier_expires_at"))
        history = billing.recent_events(str(user["id"]), 10)
    return HTMLResponse(
        templates.pricing_screen(
            user,
            current_tier=tier_name,
            query=request.url.query,
            history=history,
        ),
        headers={"cache-control": "no-store"},
    )


@app.get("/referrals", response_class=HTMLResponse)
async def referral_page(request: Request) -> Response:
    user = current_user(request)
    if not user:
        return RedirectResponse("/signin", status_code=303)
    progress = referrals.progress(str(user["id"]), base_url(request))
    return HTMLResponse(
        templates.referrals_screen(user, progress, query=request.url.query),
        headers={"cache-control": "no-store"},
    )


@app.get("/signin", response_class=HTMLResponse)
async def signin_page(request: Request) -> HTMLResponse:
    response = HTMLResponse(
        templates.signin_screen(
            ref=request.query_params.get("ref", "")[:40],
            message=templates.notice(request.url.query),
            needs_passcode=bool(SIGNIN_PASSCODE),
        )
    )
    ensure_device_cookie(request, response)
    return response


@app.get("/offline", response_class=HTMLResponse)
async def offline_page() -> HTMLResponse:
    body = """
<section class="hero">
  <span class="eyebrow">Mira · offline shell</span>
  <h1 style="margin-top:16px">You are offline.<br><em>Mira is still awake.</em></h1>
  <p>Your worker keeps executing in the cloud while this device is disconnected. Sensitive actions wait for Grant. Reconnect to see the latest Morning Brief.</p>
  <div class="row" style="margin-top:20px"><a class="btn" href="/">Try again</a><a class="btn ghost" href="/pricing">Plans</a></div>
</section>
"""
    return HTMLResponse(templates.layout("Offline · Mira", body, active="brief"))


@app.get("/r/{code}")
async def referral_redirect(code: str, request: Request) -> Response:
    cleaned = str(code or "").strip().upper()[:24]
    if not re.fullmatch(r"[A-Z0-9]{4,24}", cleaned):
        return RedirectResponse("/signin", status_code=303)
    user = current_user(request)
    if user:
        return RedirectResponse("/referrals", status_code=303)
    response = RedirectResponse(f"/signin?ref={quote(cleaned)}", status_code=303)
    ensure_device_cookie(request, response)
    response.set_cookie(
        REF_COOKIE,
        cleaned,
        max_age=30 * 24 * 60 * 60,
        httponly=True,
        secure=IS_PRODUCTION,
        samesite="lax",
        path="/",
    )
    return response


# --------------------------------------------------------------------------- auth


@app.post("/v1/auth/request")
async def auth_request(
    request: Request,
    email: str = Form(default=""),
    ref: str = Form(default=""),
    passcode: str = Form(default=""),
) -> Response:
    if not rate_allowed("auth:" + client_key(request), limit=12):
        raise HTTPException(status_code=429, detail="Too many sign-in attempts. Try again shortly.")
    if SIGNIN_PASSCODE and not security.constant_time_eq(passcode, SIGNIN_PASSCODE):
        return RedirectResponse("/signin?bad=1", status_code=303)
    normalized = security.normalize_email(email)
    if not EMAIL_RE.fullmatch(normalized):
        return RedirectResponse("/signin?invalid=1", status_code=303)
    if not rate_allowed("auth-email:" + security.hash_email(normalized), limit=6):
        return RedirectResponse("/signin?sent=1", status_code=303)

    user = accounts.create_or_get_user(normalized)
    raw_token = accounts.create_auth_token(str(user["id"]), "magic", ttl_minutes=30)
    link = f"{base_url(request)}/auth/verify?token={quote(raw_token)}"
    response: Response | None = None
    delivery_error = ""
    try:
        emailer.send_magic_link(normalized, link)
    except emailer.EmailError as exc:
        delivery_error = str(exc)

    if delivery_error:
        if IS_PRODUCTION and not SIGNIN_PASSCODE:
            return HTMLResponse(
                templates.message_screen(
                    "Sign-in email is not configured",
                    "Set an email provider, or configure MIRA_SIGNIN_PASSCODE for this deployment, then try again.",
                ),
                status_code=503,
            )
        response = HTMLResponse(
            templates.signin_screen(
                ref=ref[:40],
                needs_passcode=bool(SIGNIN_PASSCODE),
                dev_link=link,
                message='<p class="banner warn">Email is not configured on this deployment. Use this one-time link:</p>',
            )
        )
    else:
        response = RedirectResponse("/signin?sent=1", status_code=303)

    if ref and re.fullmatch(r"[A-Za-z0-9]{4,24}", ref):
        response.set_cookie(
            REF_COOKIE,
            ref.upper(),
            max_age=30 * 24 * 60 * 60,
            httponly=True,
            secure=IS_PRODUCTION,
            samesite="lax",
            path="/",
        )
    ensure_device_cookie(request, response)
    accounts.audit(str(user["id"]), "auth.requested", {})
    return response


@app.get("/auth/verify")
async def auth_verify(request: Request, token: str = "") -> Response:
    user_id = accounts.consume_auth_token(token, "magic")
    if not user_id:
        return HTMLResponse(
            templates.message_screen(
                "This link has expired",
                "One-time links last 30 minutes. Request a fresh sign-in link from the sign-in page.",
            ),
            status_code=400,
        )
    device_raw = request.cookies.get(DEVICE_COOKIE, "")
    device_hash = security.hash_device(device_raw) if device_raw else ""
    accounts.mark_email_verified(user_id)
    if device_hash:
        accounts.set_device_hash(user_id, device_hash)
    user = accounts.get_user(user_id) or {}
    ref_code = request.cookies.get(REF_COOKIE, "")
    if ref_code:
        try:
            referrals.record_referral(ref_code, user)
        except Exception:
            pass
    try:
        billing.claim_for_user(user)
    except Exception:
        pass
    user = accounts.refresh_tier(accounts.get_user(user_id)) or user
    raw_session = accounts.create_session(
        user_id, device_hash=str(user.get("device_hash") or device_hash or "")
    )
    response = RedirectResponse("/console?welcome=1", status_code=303)
    set_session_cookie(response, raw_session)
    if device_raw:
        response.set_cookie(
            DEVICE_COOKIE,
            device_raw,
            max_age=400 * 24 * 60 * 60,
            httponly=True,
            secure=IS_PRODUCTION,
            samesite="lax",
            path="/",
        )
    else:
        ensure_device_cookie(request, response)
    response.delete_cookie(REF_COOKIE, path="/")
    accounts.audit(user_id, "auth.verified", {})
    return response


@app.post("/v1/auth/logout")
async def auth_logout(request: Request) -> Response:
    accounts.revoke_session(request.cookies.get(SESSION_COOKIE, ""))
    response = RedirectResponse("/", status_code=303)
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response


# -------------------------------------------------------------------------- tasks


@app.get("/api/brief")
async def api_brief(request: Request) -> JSONResponse:
    user = require_user(request)
    brief = briefs.get_brief(user, base_url=base_url(request))
    return JSONResponse(
        {
            "day": brief.get("day"),
            "proof_code": brief.get("proof_code"),
            "share_url": brief.get("share_url"),
            "summary": brief.get("summary") or {},
        },
        headers={"cache-control": "no-store"},
    )


@app.post("/api/tasks")
async def api_create_task(request: Request) -> Response:
    user = require_user(request)
    if not rate_allowed("task:" + str(user["id"]), limit=30):
        raise HTTPException(status_code=429, detail="Too many task changes. Slow down.")
    data = await request_data(request)
    template_id = str(data.get("template") or "price_watch").strip().lower()
    if template_id == "price_watch":
        payload: Any = {
            "url": data.get("url") or "",
            "label": data.get("label") or "",
            "auto_purchase": str(data.get("auto_purchase") or "").lower() in {"1", "true", "on", "yes"},
            "checkout_url": data.get("checkout_url") or "",
        }
    elif template_id == "auto_reply":
        payload = {
            "channel": data.get("channel") or "email",
            "message": data.get("message") or "",
            "to": data.get("to") or "",
        }
    else:
        payload = {"items": data.get("items") or []}
    try:
        task = tasks.create_task(
            user,
            template_id,
            payload,
            title=str(data.get("title") or ""),
            schedule_minutes=data.get("schedule_minutes") or None,
        )
    except tasks.TaskError as exc:
        if wants_json(request):
            return error_response(402 if exc.code == "quota" else 400, str(exc))
        target = "/pricing?quota=1" if exc.code == "quota" else "/console?invalid=1"
        return RedirectResponse(target, status_code=303)
    if wants_json(request):
        return JSONResponse({"ok": True, "task": _public_task(task)}, status_code=201)
    return RedirectResponse("/console?created=1", status_code=303)


def _public_task(task: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": task.get("id"),
        "title": task.get("title"),
        "template": task.get("template"),
        "status": task.get("status"),
        "schedule_minutes": task.get("schedule_minutes"),
        "next_run_at": task.get("next_run_at"),
        "run_count": task.get("run_count"),
        "safe_hold_reason": task.get("safe_hold_reason") or "",
    }


@app.get("/api/tasks")
async def api_list_tasks(request: Request) -> JSONResponse:
    user = require_user(request)
    return JSONResponse(
        {"tasks": [_public_task(task) for task in tasks.list_tasks(str(user["id"]))]},
        headers={"cache-control": "no-store"},
    )


@app.post("/api/tasks/{task_id}/{action}")
async def api_task_action(task_id: str, action: str, request: Request) -> Response:
    user = require_user(request)
    user_id = str(user["id"])
    task = tasks.get_task(task_id[:80], user_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found.")
    outcome: dict[str, Any] = {}
    if action == "run":
        if pending_approval_count(task_id):
            return RedirectResponse("/console?approval=1", status_code=303)
        outcome = worker.run_task_once(task_id, user_id=user_id, source="manual")
    elif action == "pause":
        tasks.pause_task(task_id, user_id)
        outcome = {"status": "paused"}
    elif action == "resume":
        if pending_approval_count(task_id):
            return RedirectResponse("/console?approval=1", status_code=303)
        try:
            tasks.resume_task(task_id, user_id)
            outcome = {"status": "active"}
        except tasks.TaskError:
            outcome = {"status": "skipped"}
    elif action == "cancel":
        tasks.cancel_task(task_id, user_id)
        outcome = {"status": "cancelled"}
    else:
        raise HTTPException(status_code=404, detail="Unknown task action.")
    if wants_json(request):
        return JSONResponse({"ok": True, "result": outcome}, headers={"cache-control": "no-store"})
    if outcome.get("status") == "quota":
        return RedirectResponse("/pricing?quota=1", status_code=303)
    if outcome.get("status") == "awaiting_approval":
        return RedirectResponse("/console?approval=1", status_code=303)
    if action == "run":
        return RedirectResponse("/console?ran=1", status_code=303)
    return RedirectResponse("/console", status_code=303)


# --------------------------------------------------------------------------- push


@app.post("/api/push/subscribe")
async def push_subscribe(request: Request) -> JSONResponse:
    user = require_user(request)
    data = await request_data(request)
    try:
        result = push.register_subscription(str(user["id"]), data)
    except ValueError as exc:
        return error_response(400, str(exc))
    return JSONResponse(result, headers={"cache-control": "no-store"})


# --------------------------------------------------------------------------- cron


def cron_allowed(request: Request) -> bool:
    secret = os.environ.get("CRON_SECRET", "").strip()
    if not secret:
        return not IS_PRODUCTION
    supplied = request.headers.get("authorization", "").strip()
    if supplied.lower().startswith("bearer "):
        supplied = supplied[7:].strip()
    if not supplied:
        supplied = request.headers.get("x-cron-secret", "").strip()
    return security.constant_time_eq(supplied, secret)


def require_cron(request: Request) -> None:
    if not cron_allowed(request):
        raise HTTPException(status_code=401, detail="A valid cron secret is required.")


@app.api_route("/api/cron/tick", methods=["GET", "POST"])
async def cron_tick(request: Request) -> JSONResponse:
    require_cron(request)
    stats = worker.run_tick(limit=TICK_LIMIT, max_seconds=TICK_BUDGET_SECONDS)
    return JSONResponse(stats, headers={"cache-control": "no-store"})


@app.api_route("/api/cron/brief", methods=["GET", "POST"])
async def cron_brief(request: Request) -> JSONResponse:
    require_cron(request)
    result = briefs.run_morning_briefs(base_url=base_url(request))
    return JSONResponse(result, headers={"cache-control": "no-store"})


# ----------------------------------------------------------------------- webhooks


@app.post("/webhooks/telegram")
async def telegram_webhook(request: Request) -> JSONResponse:
    if not channels.telegram_authorized(request.headers):
        raise HTTPException(status_code=401, detail="Invalid Telegram webhook secret.")
    if not rate_allowed("tg:" + client_key(request), limit=120):
        raise HTTPException(status_code=429, detail="Too many events.")
    raw = await request.body()
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid Telegram payload.")
    parsed = channels.parse_telegram(payload if isinstance(payload, dict) else {})
    if not parsed:
        return JSONResponse({"ok": True, "ignored": True})
    result = channels.handle_inbound(parsed)
    return JSONResponse({"ok": True, "duplicate": bool(result.get("duplicate"))})


@app.get("/webhooks/whatsapp", response_class=PlainTextResponse)
async def whatsapp_verify(request: Request) -> PlainTextResponse:
    params = request.query_params
    expected = channels.whatsapp_verify_token()
    if params.get("hub.mode") == "subscribe" and security.constant_time_eq(
        params.get("hub.verify_token", ""), expected
    ) and expected:
        return PlainTextResponse(params.get("hub.challenge", ""))
    raise HTTPException(status_code=403, detail="WhatsApp verification failed.")


@app.post("/webhooks/whatsapp")
async def whatsapp_webhook(request: Request) -> JSONResponse:
    raw = await request.body()
    signature = request.headers.get("x-hub-signature-256", "")
    if not channels.whatsapp_signature_ok(raw, signature):
        raise HTTPException(status_code=401, detail="Invalid WhatsApp signature.")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid WhatsApp payload.")
    parsed = channels.parse_whatsapp(payload if isinstance(payload, dict) else {})
    if not parsed:
        return JSONResponse({"ok": True, "ignored": True})
    result = channels.handle_inbound(parsed)
    return JSONResponse({"ok": True, "duplicate": bool(result.get("duplicate"))})


@app.post("/webhooks/email")
async def email_webhook(request: Request) -> JSONResponse:
    raw = await request.body()
    if not channels.email_authorized(request.headers, raw):
        raise HTTPException(status_code=401, detail="Invalid email webhook signature.")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid email payload.")
    parsed = channels.parse_email(payload if isinstance(payload, dict) else {})
    if not parsed:
        return JSONResponse({"ok": True, "ignored": True})
    result = channels.handle_inbound(parsed)
    return JSONResponse({"ok": True, "duplicate": bool(result.get("duplicate"))})


# ------------------------------------------------------------------------ billing


@app.get("/checkout/{plan}")
async def checkout(plan: str, request: Request) -> Response:
    user = current_user(request)
    if not user:
        return RedirectResponse("/signin", status_code=303)
    selected = plans.tier(plan)
    if selected.id == "free":
        return RedirectResponse("/console", status_code=303)
    if not cashfree.checkout_available(selected.id):
        return RedirectResponse("/pricing?billing=1", status_code=303)
    try:
        url = cashfree.checkout_url(
            selected.id,
            str(user["id"]),
            base_url(request),
            email=str(user.get("email") or ""),
        )
    except cashfree.CashfreeError:
        return RedirectResponse("/pricing?billing=1", status_code=303)
    accounts.audit(str(user["id"]), "checkout.started", {"plan": selected.id})
    return RedirectResponse(url, status_code=303)


@app.post("/v1/billing/webhook")
async def billing_webhook(request: Request) -> JSONResponse:
    raw = await request.body()
    signature = request.headers.get("x-webhook-signature", "")
    timestamp = request.headers.get("x-webhook-timestamp", "")
    if not cashfree.webhook_secret():
        if IS_PRODUCTION:
            raise HTTPException(status_code=503, detail="Billing webhook secret is not configured.")
    elif not cashfree.signature_ok(raw, timestamp, signature):
        raise HTTPException(status_code=401, detail="Invalid Cashfree signature.")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid billing payload.")
    parsed = cashfree.parse_webhook(payload if isinstance(payload, dict) else {})
    result = billing.record_event(parsed)
    return JSONResponse(
        {
            "ok": True,
            "recorded": bool(result.get("recorded")),
            "applied": len(result.get("applied") or []),
        },
        headers={"cache-control": "no-store"},
    )


@app.post("/v1/billing/claim")
async def billing_claim(request: Request, reference: str = Form(default="")) -> Response:
    user = require_user(request)
    applied = billing.claim_reference(user, reference)
    target = "/pricing?claimed=1" if applied else "/pricing?claimed_missing=1"
    return RedirectResponse(target, status_code=303)


@app.get("/v1/billing/history")
async def billing_history(request: Request) -> JSONResponse:
    user = require_user(request)
    events = billing.recent_events(str(user["id"]), 20)
    return JSONResponse(
        {
            "ok": True,
            "tier": plans.effective_tier(str(user.get("tier") or "free"), user.get("tier_expires_at")),
            "history": [
                {
                    "plan": str(event.get("plan") or ""),
                    "provider": str(event.get("provider") or ""),
                    "amount": float(event.get("amount") or 0.0),
                    "currency": str(event.get("currency") or "INR"),
                    "status": str(event.get("status") or ""),
                    "applied": bool(event.get("applied_at")),
                    "reference": billing.mask_reference(str(event.get("payment_ref") or "")),
                    "created_at": str(event.get("created_at") or ""),
                }
                for event in events
            ],
        },
        headers={"cache-control": "no-store"},
    )


@app.post("/v1/billing/operator/record")
async def billing_operator_record(request: Request) -> JSONResponse:
    """Record an externally collected Cashfree payment (AgentGrid-style admin path)."""
    if not OPERATOR_SECRET:
        if IS_PRODUCTION:
            raise HTTPException(status_code=503, detail="Operator billing is not configured.")
        raise HTTPException(status_code=403, detail="Operator billing is not configured.")
    if not security.constant_time_eq(
        request.headers.get("x-mira-operator-secret", ""), OPERATOR_SECRET
    ):
        raise HTTPException(status_code=401, detail="Invalid operator secret.")
    if not rate_allowed("operator-billing:" + client_key(request), limit=30):
        raise HTTPException(status_code=429, detail="Too many operator billing requests.")
    data = await request_data(request)
    result = billing.record_operator_payment(
        str(data.get("email") or ""),
        str(data.get("plan") or ""),
        str(data.get("reference") or ""),
        amount=data.get("amount"),
        currency=str(data.get("currency") or "INR"),
    )
    reason = str(result.get("reason") or "")
    if not result.get("recorded") and reason != "duplicate":
        raise HTTPException(status_code=400, detail=reason or "Could not record payment.")
    applied = result.get("applied") or []
    return JSONResponse(
        {
            "ok": True,
            "recorded": bool(result.get("recorded")),
            "duplicate": reason == "duplicate",
            "plan": str(result.get("plan") or ""),
            "applied": len(applied),
            "reference": billing.mask_reference(str(result.get("reference") or "")),
        },
        headers={"cache-control": "no-store"},
    )


# ------------------------------------------------------------------------- proof


@app.get("/proof/{code}.svg", response_class=PlainTextResponse)
async def proof_svg(code: str) -> PlainTextResponse:
    brief = briefs.brief_by_code(code)
    if not brief:
        raise HTTPException(status_code=404, detail="Proof card not found.")
    return PlainTextResponse(
        briefs.proof_svg(brief),
        media_type="image/svg+xml",
        headers={"cache-control": "public, s-maxage=300"},
    )


@app.get("/proof/{code}", response_class=HTMLResponse)
async def proof_page(code: str, request: Request) -> HTMLResponse:
    brief = briefs.brief_by_code(code)
    if not brief:
        return HTMLResponse(
            templates.message_screen("Proof card not found", "This proof link may have expired."),
            status_code=404,
        )
    return HTMLResponse(
        templates.proof_screen(brief, base_url=base_url(request)),
        headers={"cache-control": "public, s-maxage=60"},
    )


# --------------------------------------------------------------------------- pwa


@app.get("/health")
async def health() -> JSONResponse:
    db_ok = True
    try:
        with db.transaction() as conn:
            conn.execute("SELECT 1").fetchone()
    except Exception:
        db_ok = False
    return JSONResponse(
        {
            "ok": db_ok,
            "service": "mira",
            "version": VERSION,
            "storage": "postgres" if db.postgres_enabled() else "sqlite",
            "time": clock.iso(),
        },
        status_code=200 if db_ok else 503,
        headers={"cache-control": "no-store"},
    )


@app.get("/manifest.webmanifest")
async def manifest() -> JSONResponse:
    return JSONResponse(
        content={
            "name": "Mira — always-on digital worker",
            "short_name": "Mira",
            "description": "A calm digital worker that keeps going when your device is off.",
            "start_url": "/",
            "scope": "/",
            "display": "standalone",
            "orientation": "portrait-primary",
            "background_color": "#FBF8F2",
            "theme_color": "#FBF8F2",
            "icons": [
                {"src": "/icons/icon-192.svg", "sizes": "192x192", "type": "image/svg+xml", "purpose": "any maskable"},
                {"src": "/icons/icon-512.svg", "sizes": "512x512", "type": "image/svg+xml", "purpose": "any maskable"},
            ],
        },
        media_type="application/manifest+json",
        headers={"Cache-Control": "public, s-maxage=3600"},
    )


@app.get("/sw.js", response_class=PlainTextResponse)
async def service_worker() -> PlainTextResponse:
    script = """
const CACHE = 'mira-shell-v1';
const SHELL = ['/offline', '/manifest.webmanifest', '/icons/icon-192.svg', '/icons/icon-512.svg'];
self.addEventListener('install', (event) => {
  event.waitUntil(caches.open(CACHE).then((cache) => cache.addAll(SHELL)).then(() => self.skipWaiting()));
});
self.addEventListener('activate', (event) => {
  event.waitUntil(caches.keys().then((keys) => Promise.all(keys.filter((key) => key !== CACHE).map((key) => caches.delete(key)))).then(() => self.clients.claim()));
});
self.addEventListener('fetch', (event) => {
  const request = event.request;
  if (request.method !== 'GET') { return; }
  const url = new URL(request.url);
  if (url.origin !== self.location.origin) { return; }
  if (SHELL.includes(url.pathname)) {
    event.respondWith(caches.match(request).then((cached) => cached || fetch(request).then((response) => {
      const copy = response.clone();
      caches.open(CACHE).then((cache) => cache.put(request, copy));
      return response;
    })));
    return;
  }
  if (request.mode === 'navigate') {
    event.respondWith(fetch(request).catch(() => caches.match('/offline')));
  }
});
self.addEventListener('push', (event) => {
  let data = { title: 'Mira', body: 'Your worker has an update.', url: '/' };
  try { if (event.data) { data = Object.assign(data, event.data.json()); } } catch (error) {}
  event.waitUntil(self.registration.showNotification(data.title || 'Mira', {
    body: data.body || '',
    icon: '/icons/icon-192.svg',
    badge: '/icons/icon-192.svg',
    data: { url: data.url || '/' }
  }));
});
self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const url = (event.notification.data && event.notification.data.url) || '/';
  event.waitUntil(self.clients.openWindow(url));
});
"""
    return PlainTextResponse(
        script.strip(),
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/icons/icon-{size}.svg", response_class=PlainTextResponse)
async def pwa_icon(size: int) -> PlainTextResponse:
    if size not in {192, 512}:
        raise HTTPException(status_code=404, detail="Icon size not found.")
    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" viewBox="0 0 {size} {size}" role="img" aria-label="Mira">
<rect width="{size}" height="{size}" rx="{size // 5}" fill="#FBF8F2"/>
<circle cx="{size // 2}" cy="{size // 2}" r="{int(size * 0.36)}" fill="#6E7F5C"/>
<text x="{size // 2}" y="{int(size * 0.66)}" font-size="{int(size * 0.42)}" text-anchor="middle" fill="#FFFDF8" font-family="Georgia, serif" font-weight="700">M</text>
</svg>"""
    return PlainTextResponse(
        svg,
        media_type="image/svg+xml",
        headers={"Cache-Control": "public, s-maxage=3600"},
    )


@app.get("/robots.txt", response_class=PlainTextResponse)
async def robots_txt() -> str:
    return (
        "User-agent: *\nAllow: /\nDisallow: /console\nDisallow: /referrals\n"
        "Disallow: /api/\nDisallow: /webhooks/\nDisallow: /checkout/\n"
        "Disallow: /v1/\nDisallow: /auth/\nDisallow: /r/\n\n"
        f"Sitemap: {PUBLIC_BASE_URL or 'https://mira-worker.vercel.app'}/sitemap.xml\n"
    )


@app.get("/sitemap.xml", response_class=PlainTextResponse)
async def sitemap_xml() -> str:
    base = PUBLIC_BASE_URL or "https://mira-worker.vercel.app"
    pages = (("/", "1.0"), ("/pricing", "0.9"), ("/signin", "0.6"))
    urls = "".join(
        f"<url><loc>{html.escape(base)}{path}</loc><priority>{priority}</priority></url>"
        for path, priority in pages
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"{urls}</urlset>"
    )
