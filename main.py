"""Mira redirect shim.

The standalone ``mira-worker`` deployment is retired: native Mira now lives
inside Grant at https://grant-approve.vercel.app/mira. This tiny app keeps the
old domain, bookmarks, and referral links working by redirecting them into
Grant. It runs no daemons, no cron, and no database calls.

The full standalone application is preserved unchanged in ``main_legacy.py``.
"""
from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse

VERSION = "1.0.0-retired"
GRANT_BASE = "https://grant-approve.vercel.app"

# Paths that map to a specific Grant destination instead of the default /mira.
FIXED_REDIRECTS = {
    "/pricing": "/plans#bundles",
    "/referrals": "/referrals",
    "/signin": "/account",
    "/offline": "/account",
    "/console": "/account",
}

app = FastAPI(
    title="Mira (retired)",
    version=VERSION,
    description="Redirects the retired standalone Mira deployment into Grant.",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


def _target(path: str) -> str:
    if path in FIXED_REDIRECTS:
        return FIXED_REDIRECTS[path]
    if path.startswith("/r/") and len(path) > 3:
        # Referral landing links keep their code: /r/{code} -> Grant /r/{code}.
        return path
    return "/mira"


@app.get("/health")
@app.get("/healthz")
async def health() -> JSONResponse:
    return JSONResponse(
        {"status": "retired", "redirects_to": f"{GRANT_BASE}/mira", "version": VERSION},
        headers={"cache-control": "no-store"},
    )


@app.get("/{full_path:path}")
async def redirect(request: Request, full_path: str) -> RedirectResponse:
    path = "/" + full_path if full_path else "/"
    # Normalise a trailing slash except for the root path.
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")
    target = _target(path)
    query = request.url.query
    location = f"{GRANT_BASE}{target}"
    if query:
        separator = "&" if "#" in location else "?"
        if "#" in location:
            base, fragment = location.split("#", 1)
            location = f"{base}?{query}#{fragment}"
        else:
            location = f"{location}{separator}{query}"
    return RedirectResponse(location, status_code=307, headers={"cache-control": "no-store"})


# Catch-all for non-GET methods too, so old form posts still land on Grant.
@app.api_route(
    "/{full_path:path}",
    methods=["POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
    include_in_schema=False,
)
async def redirect_any(request: Request, full_path: str) -> RedirectResponse:
    return await redirect(request, full_path)
