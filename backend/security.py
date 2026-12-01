"""

"""

import os
import re
import hmac
import json
import time
import base64
import logging
from typing import Callable

from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp
from slowapi import Limiter
from slowapi.util import get_remote_address

# ── Logger ─────────────────────────────────────────────────────────────────────

audit_logger = logging.getLogger("cmp.audit")
if not audit_logger.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(
        logging.Formatter("%(asctime)s  AUDIT  %(message)s", datefmt="%Y-%m-%dT%H:%M:%SZ")
    )
    audit_logger.addHandler(handler)
    audit_logger.setLevel(logging.INFO)


def _get_real_ip(request: Request) -> str:
    """
    Return the real client IP for rate limiting.

    When CLOUDFLARE_PROXIED=true, Cloudflare sets CF-Connecting-IP to the
    original client IP before forwarding to Railway. Without this, every
    user appears to come from one of Cloudflare's proxy IPs and rate limits
    become shared across all users simultaneously.

    Falls back to the direct connection IP when the header is absent or
    when not behind Cloudflare.
    """
    if os.getenv("CLOUDFLARE_PROXIED", "").lower() in ("1", "true", "yes"):
        cf_ip = request.headers.get("cf-connecting-ip", "").strip()
        if cf_ip:
            return cf_ip
    return get_remote_address(request)


def _jwt_subject(request: Request) -> str | None:
    """
    Best-effort read of the JWT `sub` claim from the Authorization header.

    Deliberately does NOT verify the signature. This runs on every request
    purely to choose a rate-limit bucket; real verification happens straight
    afterwards in the route's get_current_user_id dependency. A forged `sub`
    only selects the forger's own bucket, which is strictly no worse than the
    spoofable IP key it replaces.

    Returns None on anything unexpected and never raises — a key_func that
    raises would turn into a 500 on every request that reaches it.
    """
    try:
        auth = request.headers.get("authorization") or ""
        if not auth.lower().startswith("bearer "):
            return None
        parts = auth[7:].strip().split(".")
        if len(parts) != 3:
            return None
        seg = parts[1]
        seg += "=" * (-len(seg) % 4)  # restore stripped base64url padding
        claims = json.loads(base64.urlsafe_b64decode(seg.encode("ascii")))
        sub = claims.get("sub")
        if isinstance(sub, str) and sub.strip():
            return sub.strip()
    except Exception:
        pass
    return None


def _user_or_ip_key(request: Request) -> str:
    """
    Rate-limit key: the authenticated user, falling back to the client IP.

    Keying authed traffic by IP puts everyone behind one NAT gateway into a
    single bucket — a crew sharing one office or job-site connection splits
    SYNC_LIMIT between them. For this product that is the normal case, not an
    edge case, so the unit of work is the user, not the address.

    Unauthenticated traffic — Stripe/PayPal webhooks, the public invoice and
    quote token pages, /health — carries no JWT and keeps exactly the per-IP
    key it has today, which is the correct unit for an anonymous caller.

    The "u:" prefix keeps a user key from ever colliding with an IP string.
    """
    sub = _jwt_subject(request)
    return f"u:{sub}" if sub else _get_real_ip(request)


limiter = Limiter(key_func=_user_or_ip_key)

# Rate limit tiers — the bucket is (key x resolved URL), where key is the
# user id for authed calls and the client IP for anonymous ones:
#   GENERAL_LIMIT  — all standard API calls
#   MESSAGING_LIMIT — email/SMS (cost-bearing operations)
#   SYNC_LIMIT      — bulk sync (heavy DB writes)
GENERAL_LIMIT   = "120/minute"
MESSAGING_LIMIT = "10/minute"
SYNC_LIMIT      = "30/minute"


SECURITY_HEADERS = {
    # Prevent MIME sniffing
    "X-Content-Type-Options": "nosniff",
    # Disallow embedding this API in a frame
    "X-Frame-Options": "DENY",
    # Enforce HTTPS for 1 year, include subdomains
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains; preload",
    # Legacy XSS filter (IE/Edge compat)
    "X-XSS-Protection": "1; mode=block",
    # Limit referrer info on cross-origin requests
    "Referrer-Policy": "strict-origin-when-cross-origin",
    # No credentials, no caching for API responses
    "Cache-Control": "no-store, no-cache, must-revalidate",
    # Minimal CSP for a pure API (no HTML served)
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
    # Remove server fingerprint
    "Server": "cmp",
}


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Attach security headers to every response."""

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        response = await call_next(request)
        for header, value in SECURITY_HEADERS.items():
            response.headers[header] = value
        return response


MAX_BODY_SIZE = 512 * 1024        # 512 KB — default for all routes
MAX_LARGE_BODY_SIZE = 10 * 1024 * 1024  # 10 MB
# Paths allowed a larger body (none by default).
_LARGE_BODY_PATHS: set = set()


class BodySizeLimitMiddleware(BaseHTTPMiddleware):
    """Reject requests whose body exceeds the per-path size limit."""

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        content_length = request.headers.get("content-length")
        if content_length:
            limit = MAX_LARGE_BODY_SIZE if request.url.path in _LARGE_BODY_PATHS else MAX_BODY_SIZE
            if int(content_length) > limit:
                max_kb = limit // 1024
                return Response(
                    content=f'{{"detail":"Request body too large (max {max_kb} KB)"}}',
                    status_code=413,
                    media_type="application/json",
                    # This middleware runs outside CORSMiddleware, so without
                    # these headers the browser hides the 413 from the app and
                    # "too large" is indistinguishable from "offline".
                    headers={
                        "Content-Type": "application/json",
                        "Vary": "Origin",
                        **_cors_headers_for(request),
                    },
                )
        return await call_next(request)


_CF_BYPASS_PATHS = {"/", "/health", "/api/stripe/platform-webhook", "/api/org/subscription/webhook", "/api/paypal/webhook"}

# Webhook paths with dynamic segments — matched by prefix
_CF_BYPASS_PREFIXES = ("/api/stripe/webhook/",)


class CloudflareOriginMiddleware(BaseHTTPMiddleware):
    """
    Validate Cloudflare origin-pull secret header.
    Only active when both CF_ORIGIN_SECRET and CLOUDFLARE_PROXIED are set.
    """

    def __init__(self, app: ASGIApp) -> None:
        super().__init__(app)
        self._secret = os.getenv("CF_ORIGIN_SECRET", "").strip()
        self._active = bool(self._secret) and os.getenv("CLOUDFLARE_PROXIED", "").lower() in ("1", "true", "yes")
        self._ray_fallback = os.getenv("CF_RAY_FALLBACK", "1").strip().lower() not in ("0", "false", "no")
        if self._active and self._ray_fallback:
            audit_logger.warning(
                "CF origin guard: CF-Ray fallback is ENABLED — any client can bypass the "
                "origin-pull check by sending a CF-Ray header. Set CF_RAY_FALLBACK=0 once "
                "the Cloudflare X-CF-Secret Transform Rule is confirmed working."
            )

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        path = request.url.path
        if (not self._active
                or path in _CF_BYPASS_PATHS
                or any(path.startswith(p) for p in _CF_BYPASS_PREFIXES)
                or request.method == "OPTIONS"):
            return await call_next(request)

        incoming = request.headers.get("x-cf-secret", "")
        # Constant-time comparison prevents timing attacks
        if not hmac.compare_digest(incoming, self._secret):
            if self._ray_fallback and request.headers.get("cf-ray", ""):
                audit_logger.info(
                    "CF origin guard: accepted via CF-Ray fallback (no valid X-CF-Secret) | path=%s",
                    path,
                )
                return await call_next(request)
            cors = _cors_headers_for(request)
            return Response(
                content='{"detail":"Forbidden"}',
                status_code=403,
                media_type="application/json",
                headers=cors,
            )
        return await call_next(request)


import base64 as _b64
import json as _json


_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)

from fastapi import HTTPException as _HTTPException


def require_uuid(value: str, param: str = "id") -> str:
    """
    Validate that a path parameter is a well-formed UUID.
    Raises HTTP 400 if not. Call at the top of every route that takes an entity ID.

    Usage:
        @app.get("/api/invoices/{inv_id}")
        def get_invoice(inv_id: str, ...):
            require_uuid(inv_id, "inv_id")
            ...
    """
    if not _UUID_RE.match(str(value or "")):
        raise _HTTPException(
            status_code=400,
            detail=f"Invalid {param} — must be a valid UUID (got '{value}')",
        )
    return value


_SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9_\-]{1,128}$")


def require_safe_id(value: str, param: str = "id") -> str:
    """
    Validate that a path parameter is a non-empty alphanumeric/dash/underscore
    string (max 128 chars). Used for entities whose IDs are not UUIDs — e.g.
    project groups use 'g' + timestamp (g1748373823456).
    Raises HTTP 400 if the value fails validation.
    """
    if not _SAFE_ID_RE.match(str(value or "")):
        raise _HTTPException(
            status_code=400,
            detail=f"Invalid {param} — must be alphanumeric/dash/underscore, 1-128 chars (got '{value}')",
        )
    return value


def _extract_user_id_from_header(request: Request) -> str:
    """Best-effort extraction of user_id from Bearer JWT (no re-validation here)."""
    auth = request.headers.get("authorization", "")
    if not auth.startswith("Bearer "):
        return "anonymous"
    token = auth.removeprefix("Bearer ").strip()
    try:
        parts = token.split(".")
        if len(parts) != 3:
            return "invalid-token"
        payload_b64 = parts[1]
        # Restore padding
        padding = 4 - len(payload_b64) % 4
        if padding != 4:
            payload_b64 += "=" * padding
        payload = _json.loads(_b64.urlsafe_b64decode(payload_b64))
        return payload.get("sub", "unknown")
    except Exception:
        return "parse-error"


MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


_CORS_ALLOWED_ORIGINS = {
    "https://app.example.com",
    "https://app.example.com",
    "http://localhost",
    "http://localhost:5500",
    "http://localhost:3000",
    "http://127.0.0.1:5500",
    "http://127.0.0.1:3000",
}


def _cors_headers_for(request: Request) -> dict:
    """Return CORS headers matching the request origin, so emergency 500s are never CORS-blocked."""
    origin = request.headers.get("origin", "")
    if origin in _CORS_ALLOWED_ORIGINS:
        return {
            "Access-Control-Allow-Origin": origin,
            "Access-Control-Allow-Credentials": "true",
        }
    return {}


class AuditLogMiddleware(BaseHTTPMiddleware):
    """Log every mutating request for compliance and forensics."""

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        if request.method not in MUTATING_METHODS:
            # Non-mutating (GET/HEAD/OPTIONS): pass through, catch any unhandled
            # exception so it doesn't escape the middleware stack as a raw crash.
            try:
                return await call_next(request)
            except Exception as exc:
                audit_logger.error(
                    "UNHANDLED %s %s | %s: %s",
                    request.method, request.url.path,
                    type(exc).__name__, exc,
                )
                return Response(
                    content='{"detail":"Internal server error"}',
                    status_code=500,
                    media_type="application/json",
                    headers=_cors_headers_for(request),
                )

        start   = time.monotonic()
        user_id = _extract_user_id_from_header(request)
        client_ip = get_remote_address(request)

        try:
            response = await call_next(request)
        except Exception as exc:
            elapsed_ms = int((time.monotonic() - start) * 1000)
            audit_logger.error(
                "UNHANDLED %s %s | user=%s | ip=%s | %dms | %s: %s",
                request.method, request.url.path,
                user_id, client_ip, elapsed_ms,
                type(exc).__name__, exc,
            )
            return Response(
                content='{"detail":"Internal server error"}',
                status_code=500,
                media_type="application/json",
                headers=_cors_headers_for(request),
            )

        elapsed_ms = int((time.monotonic() - start) * 1000)
        audit_logger.info(
            "%s %s | user=%s | ip=%s | status=%d | %dms",
            request.method,
            request.url.path,
            user_id,
            client_ip,
            response.status_code,
            elapsed_ms,
        )
        return response
