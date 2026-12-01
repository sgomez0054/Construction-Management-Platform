"""

All routes require a valid Supabase JWT in the Authorization header.
Data is scoped per user_id; every query is filtered by the authenticated user.

Endpoints follow a consistent pattern:
  GET    /api/{entity}       — list all records for authenticated user
  GET    /api/{entity}/{id}  — get single record
  POST   /api/{entity}       — create record
  PUT    /api/{entity}/{id}  — replace record
  DELETE /api/{entity}/{id}  — delete record

Special:
  GET    /api/me             — current user profile
  POST   /api/sync           — bulk upsert (localStorage migration)
  GET    /api/counter/{key}  — get next auto-increment number (invoice, job, etc.)
"""

import os
import asyncio
import logging
from datetime import datetime, timedelta, timezone, date as _date_cls
from typing import Any

logger = logging.getLogger("cmp.api")

from dotenv import load_dotenv
load_dotenv()

import sentry_sdk
from sentry_sdk.integrations.fastapi import FastApiIntegration
from sentry_sdk.integrations.starlette import StarletteIntegration
import sentry_scrub as _sentry_scrub

_sentry_dsn = os.getenv("SENTRY_DSN")
if _sentry_dsn:
    sentry_sdk.init(
        dsn=_sentry_dsn,
        integrations=[StarletteIntegration(), FastApiIntegration()],
        traces_sample_rate=0.1,
        environment=os.getenv("ENVIRONMENT", "production"),
        send_default_pii=False,
        # Provider keys never reach Sentry: the httpx integration records
        # outgoing URLs and query strings (sentry_scrub.py).
        before_send=_sentry_scrub.before_send,
        before_send_transaction=_sentry_scrub.before_send,
        before_breadcrumb=_sentry_scrub.before_breadcrumb,
    )

from fastapi import FastAPI, Depends, HTTPException, Header, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse, HTMLResponse
from slowapi.errors import RateLimitExceeded

from fastapi.exceptions import RequestValidationError

from auth import get_current_user_id
from database import get_db
from task_merge import merge_groups
from invoice_guard import keep_payment as _keep_invoice_payment, kept_view as _invoice_kept_view
from job_merge import merge_job as _merge_job, WIRE_KEY as _JOB_DIFF_KEY
import file_guard
from number_guard import (NUMBERED as _NUMBERED, NoNumberLeft as _NoNumberLeft, Numbers as _Numbers,
                          as_number as _as_record_number, is_sample as _is_sample_record,
                          keep_stored as _keep_stored_number)
from crew_merge import (
    merge_crew_member, keep_frozen_pay, redact_crew_data, is_crew_member, touched_weeks,
    REDACTED_FLAG as _CREW_REDACTED_FLAG,
)
from security import (
    limiter,
    audit_logger,
    SecurityHeadersMiddleware,
    BodySizeLimitMiddleware,
    CloudflareOriginMiddleware,
    AuditLogMiddleware,
    GENERAL_LIMIT,
    MESSAGING_LIMIT,
    SYNC_LIMIT,
    require_uuid,
    require_safe_id,
)
from models import (
    RequestBody, InvoiceBody, JobBody, QuoteBody,
    ClientBody, GroupBody, SimpleEntityBody,
    SendInvoiceEmailBody, ReceiptEmailBody, SendQuoteEmailBody, QuoteAcceptBody, QuoteRequestChangesBody,
    SendPunchNotifyBody, SettingsBody,
    StripeStatusBody, CreatePaymentLinkBody, OnboardStripeBody,
    PayPalOnboardRequest, PayPalOnboardResponse,
    PayPalCreateOrderRequest, PayPalCreateOrderResponse,
    PayPalCaptureRequest, PayPalCaptureResponse,
    PayPalStatusResponse,
    AuditEventBatch,
    OrgCreate, OrgSettingsUpdate, OrgMemberRoleUpdate, OrgMemberPermissionsUpdate, InviteCreate, InviteAccept, InviteSignup, SubscriptionCheckout,
    ConsentAcceptBody,
    BusinessDocUploadUrlRequest,
    JobPhotoUploadUrlRequest, JobPhotoStoragePathRequest,
    ExpenseReceiptUploadUrlRequest, ExpenseReceiptStoragePathRequest,
    QuoteFileUploadUrlRequest, QuoteFileStoragePathRequest,
    RequestFileUploadUrlRequest, RequestFileStoragePathRequest,
    ProjectDocFileUploadUrlRequest, ProjectDocFileStoragePathRequest,
    RecordFileUploadUrlRequest, RecordFileStoragePathRequest,
    PunchFileUploadUrlRequest, PunchFileStoragePathRequest,
)

import re as _re
# Broader safe-ID pattern for bulk_sync — accepts UUID-format IDs AND the
# custom-format IDs used by the project board: groups use 'g'+timestamp
# (e.g. g1748373823456) and tasks use 'tk'+timestamp. UUID-format IDs still
# match because they contain only hex digits and dashes within 128 chars.
_SAFE_ENTITY_ID_RE = _re.compile(r"^[a-zA-Z0-9_\-]{1,128}$")


_REQUIRED_ENV = ["SUPABASE_URL", "SUPABASE_SERVICE_KEY"]

def _validate_env():
    missing = [k for k in _REQUIRED_ENV if not os.getenv(k)]
    if missing:
        raise RuntimeError(
            f"[startup] Missing required environment variables: {', '.join(missing)}. "
            "Set them in Railway environment settings."
        )

_validate_env()

# Interactive API docs (/docs, /redoc, /openapi.json) are opt-in. Set
# ENVIRONMENT=development (or =local) to expose them; anything else — including
# an unset variable — keeps them off. Fail-closed by construction.
_DOCS_ENABLED = os.getenv("ENVIRONMENT", "").strip().lower() in ("development", "local", "dev")


_SETTINGS_CREDENTIAL_KEYS = frozenset({
    "stripeSecretKey", "stripe_secret_key",
    "stripeWebhookSecret", "stripe_webhook_secret",
    "twilioAuthToken", "twilio_auth_token",
    "resendApiKey", "resend_api_key",
})


def _strip_settings_credentials(settings: dict | None) -> dict:
    """Return a copy of a settings object with every credential key removed.

    Used whenever a settings row crosses a user boundary. The owner reading
    their OWN row is unaffected — they need the values to edit them.
    """
    if not isinstance(settings, dict):
        return {}
    return {k: v for k, v in settings.items() if k not in _SETTINGS_CREDENTIAL_KEYS}


# ── App ────────────────────────────────────────────────────────────────────────

app = FastAPI(
    title="Construction Platform API",
    description="Backend for the Construction Platform construction dashboard",
    version="1.0.0",
    docs_url="/docs" if _DOCS_ENABLED else None,
    redoc_url="/redoc" if _DOCS_ENABLED else None,
    openapi_url="/openapi.json" if _DOCS_ENABLED else None,
)

app.state.limiter = limiter

@app.exception_handler(RateLimitExceeded)
async def _rate_limit_handler(request: Request, exc: RateLimitExceeded):
    return JSONResponse(
        status_code=429,
        content={"detail": "Too many requests — please slow down."},
        headers={"Retry-After": "60"},
    )

@app.exception_handler(RequestValidationError)
async def _validation_error_handler(request: Request, exc: RequestValidationError):
    """Return a clean 422 with the first validation error message."""
    errors = exc.errors()
    first  = errors[0] if errors else {}
    field  = " → ".join(str(p) for p in first.get("loc", []))
    msg    = first.get("msg", "Validation error")
    return JSONResponse(
        status_code=422,
        content={"detail": f"{field}: {msg}" if field else msg},
    )

@app.exception_handler(Exception)
async def _unhandled_exception_handler(request: Request, exc: Exception):
    """
    Catch-all for any exception that escapes route handlers or Depends().
    Logs the full traceback and returns a clean JSON 500 instead of letting
    FastAPI/Starlette emit a raw HTML or empty response.
    Covers UnicodeDecodeError and similar low-level crashes that can't be
    caught inside a function-level try/except when they originate in a
    dependency (e.g. get_current_user_id) or middleware.
    """
    import traceback
    logger.error(
        "Unhandled exception on %s %s | %s: %s\n%s",
        request.method, request.url.path,
        type(exc).__name__, exc,
        traceback.format_exc(),
    )
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error"},
    )


        # Foreign-key violations and similar errors mean the function exists
        # and ran — that's success for the probe purpose.


_ALLOWED_ORIGINS = [
    "https://app.example.com",
    "https://app.example.com",
    # Local development
    "http://localhost",
    "http://localhost:5500",
    "http://localhost:3000",
    "http://127.0.0.1:5500",
    "http://127.0.0.1:3000",
]
_extra = os.getenv("EXTRA_CORS_ORIGINS", "")
if _extra:
    _ALLOWED_ORIGINS += [o.strip() for o in _extra.split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Accept"],
)

app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(BodySizeLimitMiddleware)
app.add_middleware(CloudflareOriginMiddleware)  # no-op unless CF_ORIGIN_SECRET + CLOUDFLARE_PROXIED are set
app.add_middleware(AuditLogMiddleware)


# Per-user TTL caches that collapse the redundant org + permission lookups
# fired by a single boot wave. A logged-in dashboard hits 16 list endpoints in
# parallel; each previously made 1-3 Supabase queries for _get_org_for_user
# plus 1 for _member_permissions before its actual data query — so up to ~64
# redundant round trips per login, all to look up information that doesn't
# change between requests. With this cache, the first request populates the
# entry and the next 15 share it.
#
# Invalidation: _invalidate_user_cache(user_id) is called from the org-write
# paths that the user is most likely to notice immediately (create org, accept
# invite, revoke member, plan change). Anything missed self-heals within
# _ORG_CACHE_TTL_SECONDS — that's the deliberately-short staleness ceiling.
#
# Thread/process scope: in-process only. Railway worker count is currently 1;
# if that ever changes, stale-by-up-to-TTL on the other workers is acceptable
# (the only things this caches are membership + role, both of which change
# rarely and via webhook-style flows that already tolerate eventual consistency).
import time as _time

_ORG_CACHE_TTL_SECONDS = 60.0
_ORG_CACHE:   dict[str, tuple[float, dict | None]]               = {}  # user_id → (ts, org_row|None)
_ROLE_CACHE:  dict[tuple[str, str], tuple[float, str]]           = {}  # (user_id, org_id) → (ts, role)
_PERMS_CACHE: dict[tuple[str, str], tuple[float, dict | None]]   = {}  # (user_id, org_id) → (ts, stored_perms|None)
_PERMS_READ_FAILED: set[tuple[str, str]] = set()


def _invalidate_user_cache(user_id: str) -> None:
    """Drop cached org + role + stored-permissions for a user. Idempotent."""
    if not user_id:
        return
    _ORG_CACHE.pop(user_id, None)
    for k in [k for k in _ROLE_CACHE if k[0] == user_id]:
        _ROLE_CACHE.pop(k, None)
    for k in [k for k in _PERMS_CACHE if k[0] == user_id]:
        _PERMS_CACHE.pop(k, None)


def _invalidate_org_cache(org_id: str) -> None:
    """Drop cached entries that reference an org_id. Used by Stripe webhook
    flows where the user_id of every member isn't immediately known."""
    if not org_id:
        return
    for k in [k for k in _ROLE_CACHE if k[1] == org_id]:
        _ROLE_CACHE.pop(k, None)
    for k in [k for k in _PERMS_CACHE if k[1] == org_id]:
        _PERMS_CACHE.pop(k, None)
    for uid in [uid for uid, (_ts, val) in _ORG_CACHE.items() if val and val.get("id") == org_id]:
        _ORG_CACHE.pop(uid, None)


def _get_org_for_user(user_id: str) -> dict | None:
    """Return the organization row for a user (owner or accepted member), or None.

    Result cached for _ORG_CACHE_TTL_SECONDS. Writes that change a user's org
    membership should call _invalidate_user_cache(user_id); writes that change
    org-wide state (plan, settings) should call _invalidate_org_cache(org_id).
    """
    now = _time.monotonic()
    cached = _ORG_CACHE.get(user_id)
    if cached and (now - cached[0]) < _ORG_CACHE_TTL_SECONDS:
        return cached[1]
    db = get_db()
    try:
        # Check if owner
        owner_res = (
            db.table("organizations")
            .select("*")
            .eq("owner_user_id", user_id)
            .limit(1)
            .execute()
        )
        if owner_res.data:
            result: dict | None = owner_res.data[0]
        else:
            # Check if accepted member
            member_res = (
                db.table("org_members")
                .select("org_id")
                .eq("user_id", user_id)
                .eq("invite_status", "accepted")
                .limit(1)
                .execute()
            )
            if member_res.data:
                org_id = member_res.data[0]["org_id"]
                org_res = db.table("organizations").select("*").eq("id", org_id).limit(1).execute()
                result = org_res.data[0] if org_res.data else None
            else:
                result = None
        _ORG_CACHE[user_id] = (now, result)
        return result
    except Exception as exc:
        # Gracefully handle the case where the org tables haven't been migrated yet.
        # PGRST205 = "Could not find the table in the schema cache" (Supabase/PostgREST).
        # Return None (no org) so all endpoints continue working in solo mode.
        err_str = str(exc)
        if "PGRST205" in err_str or "Could not find the table" in err_str:
            logger.warning(
                "_get_org_for_user: org tables not in schema cache (migration pending) "
                "— falling back to solo mode for user=%s", user_id
            )
            # Cache the None too — re-fetching on every request when the migration
            # is pending is wasted work; the warning only logs once per TTL.
            _ORG_CACHE[user_id] = (now, None)
            return None
        raise


async def get_caller_org(user_id: str = Depends(get_current_user_id)) -> dict | None:
    """FastAPI dependency — resolves the org for the calling user."""
    return _get_org_for_user(user_id)


# Grace window for past_due subscriptions. Stripe's smart-retry schedule
# attempts failed charges for ~3 weeks before transitioning to canceled —
# blocking the user on the first failed charge is a severe churn driver, so
# we honor GRACE_DAYS_PAST_DUE days from past_due_since before issuing 402.
GRACE_DAYS_PAST_DUE = 7


def _past_due_grace_active(org: dict) -> bool:
    """
    Return True while a past_due org is still within the grace window.

    Grace begins at `past_due_since` (set by the subscription webhook when
    the status transitions into past_due) and ends GRACE_DAYS_PAST_DUE days
    later. If past_due_since is missing (legacy rows predating the column),
    we fall back to `updated_at` so the grace window still applies rather
    than blocking immediately — but the webhook stamps the column on every
    future transition so this fallback will drain naturally.
    """
    from datetime import timezone
    started_at = org.get("past_due_since") or org.get("updated_at")
    if not started_at:
        return False  # No timestamp at all → can't prove grace, fail closed.
    try:
        started = datetime.fromisoformat(str(started_at).replace("Z", "+00:00"))
    except Exception:
        return False
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - started < timedelta(days=GRACE_DAYS_PAST_DUE)


def require_org_plan(org: dict | None, required_plans: list[str]) -> None:
    """
    Raise HTTP 402 if the org exists but is not on an allowed plan/status.
    Graceful degradation: if org is None (user has no org) the check passes — existing
    solo users are never blocked by this guard.

    past_due is allowed for up to GRACE_DAYS_PAST_DUE days from the moment the
    subscription entered past_due (see _past_due_grace_active). The frontend
    surfaces a dunning banner during the grace window via /api/org/subscription/status.
    """
    if org is None:
        return  # no org → pass through (solo user, existing behaviour preserved)
    status = org.get("stripe_subscription_status", "inactive")
    plan   = org.get("plan", "starter")
    if status not in ("active", "trialing"):
        # past_due: allow for the grace window before issuing 402.
        if status == "past_due" and _past_due_grace_active(org):
            pass  # still in grace → fall through to plan check
        elif status in ("inactive",):
            # Owner has not yet completed Stripe Checkout — distinct UX from
            # an expired/canceled sub. Frontend uses this to re-show the
            # plan-selection modal instead of the dunning banner.
            raise HTTPException(status_code=402, detail="Subscription setup incomplete — please choose a plan and add a payment method to continue.")
        else:
            raise HTTPException(status_code=402, detail="Upgrade required — subscription is not active")
    if plan not in required_plans:
        raise HTTPException(status_code=402, detail="Upgrade required — plan does not include this feature")


# Valid workspace roles — mirrors dashboard.html WS_ROLES.
_WS_ROLES = frozenset({"owner", "ops", "pm", "super", "coord", "crew", "client"})

# Roles with finance visibility (mirrors WS_ROLE_PERMS: owner/ops edit finance,
# pm views finance).
_FINANCE_ROLES = frozenset({"owner", "ops", "pm"})

# Legacy org-role strings mapped to workspace-role equivalents.
_LEGACY_ROLE_MAP = {"admin": "ops", "member": "crew"}


# Domain → set of valid actions. Mirrors SQL _role_default_grant in rls.sql.
_PERMISSION_DOMAINS: dict[str, frozenset] = {
    "requests":        frozenset({"view", "edit", "delete"}),
    "quotes":          frozenset({"view", "edit", "delete"}),
    "jobs":            frozenset({"view", "edit", "delete"}),
    "invoices":        frozenset({"view", "edit", "delete"}),
    "estimates":       frozenset({"view", "edit", "delete"}),
    "expenses":        frozenset({"view", "edit", "delete"}),
    "subcontractors":  frozenset({"view", "edit"}),
    "materials":       frozenset({"view", "edit"}),
    "business_docs":   frozenset({"view", "edit", "delete"}),
    "crew_management": frozenset({"view", "edit"}),
    "clients":         frozenset({"view", "edit"}),
    "reports":         frozenset({"view", "export"}),
    "org_settings":    frozenset({"manage"}),
}

# Table-name → permission-domain. Tables not listed are not gated by domain
# (e.g. project_groups, tasks — universal collaboration surfaces).
_TABLE_TO_DOMAIN: dict[str, str] = {
    "requests":           "requests",
    "quotes":             "quotes",
    "jobs":               "jobs",
    "invoices":           "invoices",
    "estimates":          "estimates",
    "estimate_templates": "estimates",
    "expenses":           "expenses",
    "receipts":           "invoices",
    "subcontractors":     "subcontractors",
    "materials":          "materials",
    "business_documents": "business_docs",
    "clients":            "clients",
    "crew":               "crew_management",
    # Business Financial Dashboard inputs (cash accounts / subscriptions /
    # debts). Gated under the expenses domain — same sensitivity class, and
    # it avoids growing the permission matrix for one module.
    "finance_records":    "expenses",
}


def _p(view=False, edit=False, delete=False, export=False, manage=False, use=False) -> dict:
    """Build a permission action dict; only true keys included."""
    out: dict[str, bool] = {}
    if view:   out["view"]   = True
    if edit:   out["edit"]   = True
    if delete: out["delete"] = True
    if export: out["export"] = True
    if manage: out["manage"] = True
    if use:    out["use"]    = True
    return out


# Per-role defaults. Owner is omitted (always full access — handled at resolver).
# This MUST mirror SQL _role_default_grant in rls.sql exactly.
_ROLE_DEFAULT_PERMISSIONS: dict[str, dict[str, dict[str, bool]]] = {
    "ops": {
        "requests":        _p(view=True, edit=True, delete=True),
        "quotes":          _p(view=True, edit=True, delete=True),
        "jobs":            _p(view=True, edit=True, delete=True),
        "invoices":        _p(view=True, edit=True, delete=True),
        "estimates":       _p(view=True, edit=True, delete=True),
        "expenses":        _p(view=True, edit=True, delete=True),
        "subcontractors":  _p(view=True, edit=True),
        "materials":       _p(view=True, edit=True),
        "business_docs":   _p(view=True, edit=True, delete=True),
        "crew_management": _p(view=True, edit=True),
        "clients":         _p(view=True, edit=True),
        "reports":         _p(view=True, export=True),
        "org_settings":    _p(manage=True),
    },
    "pm": {
        "requests":        _p(view=True, edit=True, delete=True),
        "quotes":          _p(view=True, edit=True, delete=True),
        "jobs":            _p(view=True, edit=True, delete=True),
        "invoices":        _p(view=True, edit=True),
        "estimates":       _p(view=True, edit=True),
        "expenses":        _p(view=True),
        "subcontractors":  _p(view=True, edit=True),
        "materials":       _p(view=True, edit=True),
        "business_docs":   _p(view=True, edit=True),
        "crew_management": _p(view=True),
        "clients":         _p(view=True, edit=True),
        "reports":         _p(view=True),
    },
    "super": {
        "requests":        _p(view=True),
        "jobs":            _p(view=True, edit=True),
        "expenses":        _p(view=True, edit=True),
        "subcontractors":  _p(view=True),
        "materials":       _p(view=True, edit=True),
        "business_docs":   _p(view=True, edit=True),
        "crew_management": _p(view=True),
    },
    "coord": {
        "requests":        _p(view=True, edit=True),
        "quotes":          _p(view=True),
        "jobs":            _p(view=True),
        "invoices":        _p(view=True, edit=True),
        "materials":       _p(view=True),
        "business_docs":   _p(view=True, edit=True),
        "clients":         _p(view=True),
    },
    "crew": {
        "jobs":      _p(view=True),
        "expenses":  _p(view=True),  # own only — enforced via user_id at app layer
        "materials": _p(view=True),
        "business_docs": _p(view=True),
    },
}


def _all_true_permissions() -> dict[str, dict[str, bool]]:
    """Owner / solo user — every domain.action grants True."""
    return {d: {a: True for a in actions} for d, actions in _PERMISSION_DOMAINS.items()}


def _shallow_copy_perms(d: dict) -> dict:
    """Per-domain shallow copy so callers can mutate without affecting defaults."""
    return {k: dict(v) for k, v in d.items()}


def _resolve_caller_role(user_id: str, org: dict | None) -> str:
    """
    Return the caller's workspace role — one of WS_ROLES.

    Solo users (no org) return 'owner' — graceful degradation matching
    require_org_plan. The org's owner_user_id is always 'owner' regardless of
    what's stored. Legacy 'admin'/'member' strings are mapped to 'ops'/'crew'.
    Unknown/unresolved roles default to 'crew' (safest — no finance access).

    Result cached in _ROLE_CACHE for _ORG_CACHE_TTL_SECONDS — see the cache
    block above for invalidation semantics.
    """
    if not org:
        return "owner"
    if org.get("owner_user_id") == user_id:
        return "owner"
    now = _time.monotonic()
    key = (user_id, org["id"])
    cached = _ROLE_CACHE.get(key)
    if cached and (now - cached[0]) < _ORG_CACHE_TTL_SECONDS:
        return cached[1]
    role = "crew"
    try:
        db = get_db()
        res = (
            db.table("org_members")
            .select("role")
            .eq("org_id", org["id"])
            .eq("user_id", user_id)
            .eq("invite_status", "accepted")
            .limit(1)
            .execute()
        )
        if res.data:
            stored = (res.data[0].get("role") or "").strip()
            if stored in _WS_ROLES:
                role = stored
            elif stored in _LEGACY_ROLE_MAP:
                role = _LEGACY_ROLE_MAP[stored]
    except Exception:
        return role   # "crew" for this call only: a failed read is not cached
    _ROLE_CACHE[key] = (now, role)
    return role


def _role_can_see_finance(role: str | None) -> bool:
    """Finance tables are visible to owner, ops, pm. All others are blocked."""
    return role in _FINANCE_ROLES


async def get_caller_role(
    user_id: str = Depends(get_current_user_id),
    org: dict | None = Depends(get_caller_org),
) -> str:
    """FastAPI dependency — resolves the caller's org role."""
    return _resolve_caller_role(user_id, org)


def _member_permissions(user_id: str, org: dict | None) -> dict[str, dict[str, bool]]:
    """
    Resolve effective per-domain permissions for a user.

    Resolution order:
      1. Solo user (no org) or org owner → all-true (full access).
      2. Read org_members.permissions JSONB; merge over role defaults so that
         adding a new domain later doesn't break legacy stored permission
         dicts — unmentioned domains fall through to role defaults.
      3. Otherwise return role defaults.
    """
    if not org:
        return _all_true_permissions()
    if org.get("owner_user_id") == user_id:
        return _all_true_permissions()

    role = _resolve_caller_role(user_id, org)
    if role == "owner":  # defensive — shouldn't happen given the owner check above
        return _all_true_permissions()

    defaults = _ROLE_DEFAULT_PERMISSIONS.get(role, {})
    # Cached stored-permissions lookup. The merged dict is rebuilt on every call
    # so the cache returns the immutable DB shape, not the per-caller merged
    # result — callers can mutate the returned dict without poisoning the cache.
    now = _time.monotonic()
    key = (user_id, org["id"])
    stored: dict | None = None
    cached = _PERMS_CACHE.get(key)
    if cached and (now - cached[0]) < _ORG_CACHE_TTL_SECONDS:
        stored = cached[1]
    else:
        try:
            db  = get_db()
            res = (
                db.table("org_members")
                .select("permissions")
                .eq("org_id", org["id"])
                .eq("user_id", user_id)
                .eq("invite_status", "accepted")
                .limit(1)
                .execute()
            )
            if res.data and isinstance(res.data[0].get("permissions"), dict):
                stored = res.data[0]["permissions"]
        except Exception:
            _PERMS_READ_FAILED.add(key)
            stored = None
        else:
            _PERMS_READ_FAILED.discard(key)
            _PERMS_CACHE[key] = (now, stored)

    merged = _shallow_copy_perms(defaults)
    if stored:
        for domain, actions in stored.items():
            if domain not in _PERMISSION_DOMAINS or not isinstance(actions, dict):
                continue
            if domain not in merged:
                merged[domain] = {}
            for action, val in actions.items():
                if action in _PERMISSION_DOMAINS[domain]:
                    merged[domain][action] = bool(val)
    return merged


def _can_access(user_id: str, org: dict | None, domain: str, action: str) -> bool:
    """Return True iff the caller has the given permission."""
    perms = _member_permissions(user_id, org)
    return bool(perms.get(domain, {}).get(action, False))


def _assert_can(user_id: str, org: dict | None, domain: str, action: str) -> None:
    """Raise 403 unless the caller has the given permission."""
    if not _can_access(user_id, org, domain, action):
        raise HTTPException(
            status_code=403,
            detail=f"You don't have permission to {action} {domain.replace('_', ' ')}",
        )


def _validate_permissions_payload(payload: dict) -> dict:
    """
    Validate and normalize a permissions JSONB payload from a PATCH request.
    Drops unknown domains/actions silently (forward-compat). Coerces values to bool.
    Returns the cleaned dict — safe to write straight to DB.
    """
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="permissions must be an object")
    cleaned: dict[str, dict[str, bool]] = {}
    for domain, actions in payload.items():
        if domain not in _PERMISSION_DOMAINS:
            continue  # ignore unknown domain silently (forward-compat)
        if not isinstance(actions, dict):
            continue
        clean_actions: dict[str, bool] = {}
        for action, val in actions.items():
            if action in _PERMISSION_DOMAINS[domain]:
                clean_actions[action] = bool(val)
        cleaned[domain] = clean_actions
    return cleaned


async def get_caller_permissions(
    user_id: str = Depends(get_current_user_id),
    org: dict | None = Depends(get_caller_org),
) -> dict[str, dict[str, bool]]:
    """FastAPI dependency — resolves the caller's effective permissions once per request."""
    return _member_permissions(user_id, org)


def _resolve_permissions_for_org_id(user_id: str, org_id: str | None) -> dict[str, dict[str, bool]]:
    """
    Lazy permission resolution given only an org_id (used by helpers that don't
    have the full org dict). Falls back to all-true when org_id is None or the
    org row can't be found.
    """
    if not org_id:
        return _all_true_permissions()
    try:
        db  = get_db()
        res = db.table("organizations").select("id, owner_user_id").eq("id", org_id).limit(1).execute()
        if not res.data:
            return _all_true_permissions()
        return _member_permissions(user_id, res.data[0])
    except Exception:
        return _all_true_permissions()


def _list_org_aware(
    table: str,
    user_id: str,
    org_id: str | None,
    caller_role: str | None = None,    # legacy param — kept for back-compat, no longer used for gating
    permissions: dict | None = None,    # preferred — pass when handler already resolved them
    shared_visible=None,                # optional per-row predicate — see below
) -> list:
    """
    List rows owned by user OR belonging to the user's org.

    Permission gate:
      - The caller's own rows are ALWAYS returned (rows where user_id matches).
      - Org-shared rows (different user_id, matching org_id) are returned only
        if the caller has the table's domain.view permission.
      - Tables not mapped in _TABLE_TO_DOMAIN (project_groups, tasks) bypass
        the permission check — they are universal collaboration surfaces.
      - shared_visible(row) -> bool, when given, REPLACES the table-level
        domain.view check for a table whose rows are not all one permission
        domain (crew: crew members / subcontractors / payroll docs): the
        shared rows are fetched and each one is kept iff the predicate says
        so. The caller's own rows are never passed through it.

    The legacy caller_role param is retained for signature compatibility with
    older call sites; it is ignored. Permission resolution always wins.
    """
    db = get_db()

    # Both selects are PAGED. An unbounded select is at the mercy of PostgREST's
    # db-max-rows: left unset the response grows with the org, and once set it
    # truncates SILENTLY — with no error and, because the order is
    # created_at DESC, it is the OLDEST rows that disappear. Paging is correct
    # under either setting. Same PAGE/.range() idiom as the cron sweeps.
    PAGE = 1000

    def _fetch_all(build_query) -> list:
        """Drain a query in PAGE-sized windows. build_query() must return a
        FRESH builder each call — a supabase-py builder is consumed on
        .execute() and cannot be re-ranged."""
        out: list = []
        offset = 0
        while True:
            batch = build_query().range(offset, offset + PAGE - 1).execute().data or []
            out.extend(batch)
            if len(batch) < PAGE:
                return out
            offset += PAGE

    rows: list = _fetch_all(
        lambda: db.table(table)
        .select("*")
        .eq("user_id", user_id)
        .order("created_at", desc=True)
    )

    if not org_id:
        return rows

    domain = _TABLE_TO_DOMAIN.get(table)
    if domain and shared_visible is None:
        if permissions is None:
            permissions = _resolve_permissions_for_org_id(user_id, org_id)
        if not bool(permissions.get(domain, {}).get("view", False)):
            return rows  # caller cannot view shared rows in this domain

    shared = _fetch_all(
        lambda: db.table(table)
        .select("*")
        .eq("org_id", org_id)
        .neq("user_id", user_id)
        .order("created_at", desc=True)
    )
    if shared_visible is not None:
        shared = [r for r in shared if shared_visible(r)]
    return rows + shared


def _delete_org_aware(
    table: str,
    record_id: str,
    user_id: str,
    org_id: str | None,
    permissions: dict | None = None,
    row_check=None,
) -> dict:
    """
    Delete a row if the caller owns it OR it belongs to their org AND they
    have domain.delete permission. Caller can always delete their own rows
    regardless of permission state (own-data is always editable by owner).


    row_check(row), when given, runs after the 404 / tenant checks and before
    the delete, with the stored row INCLUDING `data`; it raises HTTPException
    to refuse. It lets a table whose rows are several kinds (crew) decide by
    the STORED row's kind.
    """
    db  = get_db()
    cols = "id, user_id, org_id, data" if row_check is not None else "id, user_id, org_id"
    chk = db.table(table).select(cols).eq("id", record_id).execute()
    if not chk.data:
        raise HTTPException(status_code=404, detail=f"{table} {record_id} not found")
    row    = chk.data[0]
    owned  = row.get("user_id") == user_id
    in_org = bool(org_id) and row.get("org_id") == org_id

    if not owned and not in_org:
        raise HTTPException(status_code=403, detail="Not authorized to delete this record")

    if row_check is not None:
        row_check(row)

    # Permission check for org-shared rows the caller doesn't own.
    # A row_check REPLACES the table-level domain (crew: a sub is decided by
    # `subcontractors`, a crew member by `crew_management` — see _CrewAccess).
    if not owned and in_org and row_check is None:
        domain = _TABLE_TO_DOMAIN.get(table)
        actions = _PERMISSION_DOMAINS.get(domain, frozenset()) if domain else frozenset()
        needed = "delete" if "delete" in actions else ("edit" if "edit" in actions else None)
        if needed:
            if permissions is None:
                permissions = _resolve_permissions_for_org_id(user_id, org_id)
            if not bool(permissions.get(domain, {}).get(needed, False)):
                raise HTTPException(
                    status_code=403,
                    detail=f"You don't have permission to delete {domain.replace('_', ' ')}",
                )

    res = db.table(table).delete().eq("id", record_id).execute()
    return res.data[0] if res.data else {"deleted": True}


def _get_one_org_aware(
    table: str,
    record_id: str,
    user_id: str,
    org_id: str | None,
    permissions: dict | None = None,
) -> dict:
    """
    Fetch a single record if the caller owns it OR it belongs to their org
    AND they have domain.view permission. Returns 404 (not 403) on permission
    miss to avoid leaking the existence of records the caller can't see.
    """
    db  = get_db()
    res = db.table(table).select("*").eq("id", record_id).execute()
    if not res.data:
        raise HTTPException(status_code=404, detail=f"{table} {record_id} not found")
    row    = res.data[0]
    owned  = row.get("user_id") == user_id
    in_org = bool(org_id) and row.get("org_id") == org_id
    if not owned and not in_org:
        raise HTTPException(status_code=404, detail=f"{table} {record_id} not found")

    if not owned and in_org:
        domain = _TABLE_TO_DOMAIN.get(table)
        if domain:
            if permissions is None:
                permissions = _resolve_permissions_for_org_id(user_id, org_id)
            if not bool(permissions.get(domain, {}).get("view", False)):
                raise HTTPException(status_code=404, detail=f"{table} {record_id} not found")
    return row


def _assert_can_write(table: str, user_id: str, org: dict | None, action: str = "edit") -> None:
    """
    Gate POST/PUT/DELETE handlers on a CRUD table.

    - Solo users (no org) and org owners always pass.
    - Tables not mapped in _TABLE_TO_DOMAIN bypass the check.
    - Otherwise enforces _can_access(domain, action) — raises 403 on failure.
    """
    if not org or org.get("owner_user_id") == user_id:
        return
    domain = _TABLE_TO_DOMAIN.get(table)
    if not domain:
        return
    if action not in _PERMISSION_DOMAINS.get(domain, frozenset()):
        return  # action not defined for this domain (e.g. delete on a view-only domain)
    _assert_can(user_id, org, domain, action)


def _preserve_ownership(table: str, record_id: str, caller_id: str, org_id: str | None) -> tuple[str, str | None]:
    """
    For UPDATE routes: look up the existing record's user_id and org_id.
    Verifies the caller is the owner or an org member. Returns (owner_user_id, record_org_id)
    so the upsert preserves original ownership instead of overwriting with the editor's id.
    Falls back to caller_id if the record doesn't exist yet (new record via PUT).
    """
    db = get_db()
    chk = db.table(table).select("user_id, org_id").eq("id", record_id).execute()
    if not chk.data:
        return caller_id, org_id
    row    = chk.data[0]
    owned  = row.get("user_id") == caller_id
    in_org = org_id and row.get("org_id") == org_id
    if not owned and not in_org:
        raise HTTPException(status_code=403, detail="Not authorized to update this record")
    # Keep original owner; promote org_id if it wasn't set before
    return row["user_id"], row.get("org_id") or org_id


def _numbers_in_use(table: str, user_id: str, org_id: str | None) -> _Numbers:
    """The numbers the caller's company holds for one kind of record (number_guard.py).

    Every row of that kind in the company, whatever the caller may VIEW: a
    number is unique in the company, not in what one member can see. Only the
    id, the number and the sample flag are read. Paged like _list_org_aware.
    Raises when the read fails; each caller decides what that means.
    """
    column = _NUMBERED[table][1]
    cols = f"id, {column}, data->_sample"
    db = get_db()
    PAGE = 1000

    def _fetch_all(build_query) -> list:
        out: list = []
        offset = 0
        while True:
            batch = build_query().order("id").range(offset, offset + PAGE - 1).execute().data or []
            out.extend(batch)
            if len(batch) < PAGE:
                return out
            offset += PAGE

    rows = _fetch_all(lambda: db.table(table).select(cols).eq("user_id", user_id))
    if org_id:
        rows += _fetch_all(lambda: db.table(table).select(cols).eq("org_id", org_id).neq("user_id", user_id))
    return _Numbers(table, rows)


def _settle_record_number(table: str, record_id: str, data: dict, user_id: str, org_id: str | None) -> dict:
    """POST or PUT of one invoice, quote, job or request: the rule /api/sync
    applies (number_guard.py). A stored number stays; a new record whose number
    another record holds gets the next one. Call it after the ownership check.
    """
    key, column = _NUMBERED[table]
    stored = get_db().table(table).select(f"id, {column}").eq("id", record_id).execute()
    if stored.data:
        # A stored record is never given another number: it keeps the one it
        # has, and one stored without a number is stored as sent.
        return _keep_stored_number(table, data, stored.data[0].get(column))[0]
    if _as_record_number(data.get(key)) is None or _is_sample_record(data):
        return data
    try:
        numbers = _numbers_in_use(table, user_id, org_id)
    except Exception as exc:
        logger.error("number check failed | %s | %s: %s", table, type(exc).__name__, exc)
        raise HTTPException(status_code=503, detail="The record's number could not be checked. Please try again.")
    try:
        settled, change = numbers.settle(dict(data, id=record_id))
    except _NoNumberLeft:
        raise HTTPException(status_code=409, detail="This record's number is already in use and no number is left to give it.")
    return dict(data, **{key: settled[key]}) if change else data


# ── Health ─────────────────────────────────────────────────────────────────────

@app.get("/")
def root():
    return {"status": "ok", "service": "cmp-api"}

@app.get("/health")
def health():
    return {"status": "ok", "timestamp": datetime.utcnow().isoformat()}

@app.head("/health")
def health_head():
    return JSONResponse(status_code=200, content=None)

@app.get("/health/deep")
def health_deep():
    """
    Deeper liveness check — confirms the Supabase connection is reachable
    before returning 200. `/health` remains a static liveness probe for
    Railway so a transient DB outage doesn't kill the container, but
    monitoring tools and uptime dashboards can hit `/health/deep` to catch
    database unreachability that the static probe would miss.

    Returns 503 on any DB failure so upstream monitors can alert.
    """
    try:
        db = get_db()
        # Cheap, bounded query — LIMIT 1 on a tiny table, no filter. We only
        # care that Supabase responds; the row content is irrelevant.
        db.table("user_settings").select("user_id").limit(1).execute()
        return {"status": "ok", "db": "ok", "timestamp": datetime.utcnow().isoformat()}
    except Exception as exc:
        logger.warning("health_deep: supabase check failed: %s", exc)
        return JSONResponse(
            status_code=503,
            content={
                "status": "degraded",
                "db": "unreachable",
                "timestamp": datetime.utcnow().isoformat(),
            },
        )


# ── Current User ───────────────────────────────────────────────────────────────

@app.get("/api/me")
@limiter.limit(GENERAL_LIMIT)
async def get_me(request: Request, user_id: str = Depends(get_current_user_id)):
    """Return the authenticated user's UUID. Useful as an auth test."""
    return {"user_id": user_id}


# ── Email Registration Check (pre-login, no auth) ─────────────────────────────

@app.post("/api/auth/check-email")
@limiter.limit("10/minute")
async def check_email_registered(request: Request):
    """
    Check whether an email address exists in Supabase auth.
    Used by the login page to gate the password reset flow — avoids the
    misleading "reset link sent" message for unregistered addresses.

    Returns { "registered": true | false }.
    No auth required (used pre-login). Rate-limited to 10/min to limit
    enumeration risk; intentional trade-off for better UX.
    """
    import httpx as _httpx

    body  = await request.json()
    email = (body.get("email") or "").strip().lower()
    if not email or "@" not in email:
        raise HTTPException(status_code=422, detail="Invalid email address.")

    supabase_url = os.getenv("SUPABASE_URL", "")
    service_key  = os.getenv("SUPABASE_SERVICE_KEY", "")

    try:
        async with _httpx.AsyncClient() as client:
            resp = await client.get(
                f"{supabase_url}/auth/v1/admin/users",
                params={"email": email},
                headers={
                    "Authorization": f"Bearer {service_key}",
                    "apikey": service_key,
                },
                timeout=5.0,
            )
        if resp.status_code != 200:
            # Degrade gracefully — let the reset attempt proceed
            return {"registered": True}
        data  = resp.json()
        users = data.get("users") or []
        registered = any(
            (u.get("email") or "").lower() == email for u in users
        )
    except Exception:
        # Network / parse failure — degrade gracefully
        return {"registered": True}

    return {"registered": registered}


# ── Session Management ─────────────────────────────────────────────────────────

@app.post("/api/auth/revoke-sessions")
@limiter.limit("5/hour")
async def revoke_sessions(request: Request, authorization: str = Header(...), user_id: str = Depends(get_current_user_id)):
    """
    Revoke active Supabase sessions for the authenticated user.

    Body: { "scope": "others" | "global" }
      - "others"  → revoke all other sessions, keep the current one active
      - "global"  → revoke all sessions including the current one (full sign-out everywhere)

    Forwards the user's own JWT to Supabase's /auth/v1/logout endpoint.
    Rate-limited to 5 attempts per hour to prevent abuse.
    """
    import httpx as _httpx

    body  = await request.json()
    scope = body.get("scope", "others")
    if scope not in ("others", "global", "local"):
        scope = "others"

    token = authorization.removeprefix("Bearer ").strip()

    async with _httpx.AsyncClient() as client:
        resp = await client.post(
            f"{os.getenv('SUPABASE_URL', '')}/auth/v1/logout?scope={scope}",
            headers={
                "Authorization": f"Bearer {token}",
                "apikey": os.getenv("SUPABASE_SERVICE_KEY", ""),
                "Content-Type": "application/json",
            },
            timeout=5.0,
        )
        # Supabase returns 204 No Content on success
        if resp.status_code not in (200, 204):
            raise HTTPException(status_code=502, detail="Failed to revoke sessions — Supabase returned an error")

    return {"revoked": True, "scope": scope}


# ── Account Deletion (GDPR right to erasure) ───────────────────────────────────

_ALL_USER_TABLES = [
    "project_groups", "tasks", "requests", "invoices", "jobs", "quotes",
    "clients", "user_settings", "user_counters", "estimates", "estimate_templates",
    "expenses", "crew", "materials", "punch_lists",
    "user_paypal", "user_stripe", "receipts",
    "finance_records",
    "business_documents",
    "user_consents",
    "invoice_views",
]

@app.delete("/api/account")
@limiter.limit("3/hour")
async def delete_account(request: Request, user_id: str = Depends(get_current_user_id)):
    """
    Permanently delete all data for the authenticated user across all tables.
    This satisfies GDPR/CCPA right-to-erasure requests.

    - First hands every company record the user created in an org someone
      else owns (_ORG_DATA_TABLES rows stamped with that org) to the org owner
      — those are the company's, not the employee's (2026-11-01). Fails closed.
    - Then deletes every remaining row where user_id matches across all
      _ALL_USER_TABLES.
    - Also removes the user's org_members row(s) and orphans any organization
      they solely owned (owner_user_id set to NULL) so downstream data tables
      referencing that org don't block deletion.
    - Deletes the Supabase Auth account via the admin API so the user cannot
      sign back in with the same credentials. This is the final, irreversible
      step in a GDPR Art. 17 erasure request.
    - Rate-limited to 3 attempts/hour to prevent accidental mass deletions.
    - This action is irreversible.
    """
    db = get_db()
    deleted: dict[str, int] = {}

    reowned = 0
    try:
        _orgs = sorted({r["org_id"] for r in (db.table("org_members").select("org_id").eq("user_id", user_id)
                                              .execute().data or []) if r.get("org_id")})
        _owners = {}
        if _orgs:
            for _o in (db.table("organizations").select("id, owner_user_id").in_("id", _orgs).execute().data or []):
                if _o.get("owner_user_id") and _o["owner_user_id"] != user_id:
                    _owners[_o["id"]] = _o["owner_user_id"]
        for _org_id, _owner in _owners.items():
            for table in _ORG_DATA_TABLES:
                res = (db.table(table).update({"user_id": _owner})
                         .eq("user_id", user_id).eq("org_id", _org_id).execute())
                reowned += len(res.data) if res.data else 0
        deleted["org_records_kept"] = reowned
    except Exception as exc:
        # Fail closed: nothing has been erased yet, and the sweep below would
        # destroy company records that failed to move.
        import logging
        logging.getLogger("cmp.audit").warning(
            "account_delete: failed to hand company records to the org owner user=%s error=%s", user_id, exc
        )
        raise HTTPException(status_code=503, detail="Could not hand your company's records to the company owner — nothing was deleted. Please try again.")

    for table in _ALL_USER_TABLES:
        try:
            res = db.table(table).delete().eq("user_id", user_id).execute()
            deleted[table] = len(res.data) if res.data else 0
        except Exception as exc:
            # Log but continue — partial deletion is better than no deletion
            import logging
            logging.getLogger("cmp.audit").warning(
                "account_delete: failed on table=%s user=%s error=%s", table, user_id, exc
            )
            deleted[table] = -1  # -1 signals failure on this table

    # Org membership cleanup — remove the user's row(s) from org_members so no
    # orphaned membership records retain their user_id. Pending invites that
    # haven't been accepted (user_id NULL) are not touched here; those are
    # keyed by invited_email and expire naturally.
    try:
        res = db.table("org_members").delete().eq("user_id", user_id).execute()
        deleted["org_members"] = len(res.data) if res.data else 0
    except Exception as exc:
        import logging
        logging.getLogger("cmp.audit").warning(
            "account_delete: failed on org_members user=%s error=%s", user_id, exc
        )
        deleted["org_members"] = -1

    # Orphan any organization this user solely owned. We set owner_user_id to
    # NULL rather than deleting the org, because the org may still have data
    # rows (from former members) whose org_id FK is ON DELETE NO ACTION —
    # deleting the org would fail. Orphaned orgs can be reviewed and removed
    # manually by ops. This removes the last PII link from user -> org.
    try:
        res = (
            db.table("organizations")
              .update({"owner_user_id": None})
              .eq("owner_user_id", user_id)
              .execute()
        )
        deleted["organizations_orphaned"] = len(res.data) if res.data else 0
    except Exception as exc:
        import logging
        logging.getLogger("cmp.audit").warning(
            "account_delete: failed to orphan organizations user=%s error=%s", user_id, exc
        )
        deleted["organizations_orphaned"] = -1

    # Final step — delete the Supabase Auth record itself. Without this the
    # user could sign back in with the same email/password, land on an empty
    # dashboard, and seed fresh sample data — making the "deletion" feel
    # cosmetic. The admin DELETE endpoint fully removes the auth.users row
    # and invalidates all active sessions for the user.
    auth_deleted = False
    try:
        import httpx as _httpx
        supa_url = os.getenv("SUPABASE_URL", "")
        service_key = os.getenv("SUPABASE_SERVICE_KEY", "")
        if supa_url and service_key:
            with _httpx.Client(timeout=10.0) as c:
                r = c.delete(
                    f"{supa_url}/auth/v1/admin/users/{user_id}",
                    headers={
                        "Authorization": f"Bearer {service_key}",
                        "apikey":        service_key,
                    },
                )
                # 200 OK or 204 No Content both mean the user is gone.
                # 404 means the user was already deleted — treat as success.
                auth_deleted = r.status_code in (200, 204, 404)
                if not auth_deleted:
                    import logging
                    logging.getLogger("cmp.audit").error(
                        "account_delete: auth delete failed user=%s status=%s body=%s",
                        user_id, r.status_code, r.text[:200],
                    )
    except Exception as exc:
        import logging
        logging.getLogger("cmp.audit").error(
            "account_delete: auth delete exception user=%s error=%s", user_id, exc
        )
        auth_deleted = False

    return {
        "deleted": True,
        "user_id": user_id,
        "tables": deleted,
        "auth_deleted": auth_deleted,
        "note": (
            "Account and all data permanently deleted."
            if auth_deleted else
            "Data deleted — but auth record removal failed. Please email support@example.com to finalize."
        ),
    }


# ── App Config (public defaults) ───────────────────────────────────────────────

@app.get("/api/config")
@limiter.limit("10/minute")
async def get_config(request: Request, user_id: str = Depends(get_current_user_id)):
    """
    Return app-wide defaults for authenticated users.

    """
    return {
        "mapbox_token":          os.getenv("MAPBOX_TOKEN", ""),
        "needs_onboarding":      _get_org_for_user(user_id) is None,
        # Legal consent gate — frontend uses these to decide whether to show
        # the consent modal on load. Bumping CURRENT_POLICY_VERSION below
        # forces every signed-in user to re-accept on their next page load.
        "policy_version":        CURRENT_POLICY_VERSION,
        "policy_document_set":   CURRENT_DOCUMENT_SET,
    }


@app.get("/api/bootstrap")
@limiter.limit(GENERAL_LIMIT)
async def bootstrap(request: Request, user_id: str = Depends(get_current_user_id)):
    """
    Bundled boot endpoint — returns me + config + settings + org in one round trip.

    Replaces 4 separate calls that dashboard.html previously made in parallel at
    page load. Bundling collapses 4 JWT verifications + duplicate org lookups
    (both /api/config and /api/org/me call _get_org_for_user) into a single
    request, materially cutting time-to-populated-UI after login.

    Response shape is the union of the four originals — clients can read each
    sub-object exactly as if they had called the individual endpoint:
      {
        "me":       same as /api/me
        "config":   same as /api/config
        "settings": same as /api/settings (the user_settings.data object)
        "org":      same as /api/org/me (null when the user has no org)
      }
    """
    db = get_db()

    # Resolve org once and reuse for config (needs_onboarding) + settings
    # fallback + org payload — avoids the duplicate lookup the original
    # endpoints did when called separately.
    org = _get_org_for_user(user_id)


    # Settings — mirrors GET /api/settings, including the org-member fallback
    # to the owner's settings row when the caller has no personal row yet.
    settings_res = db.table("user_settings").select("data").eq("user_id", user_id).execute()
    if settings_res.data:
        settings = settings_res.data[0]["data"]
    elif org and org.get("owner_user_id") and org["owner_user_id"] != user_id:
        owner_res = db.table("user_settings").select("data").eq("user_id", org["owner_user_id"]).execute()
        settings = _strip_settings_credentials(owner_res.data[0]["data"]) if owner_res.data else {}
    else:
        settings = {}

    # Config — mirrors GET /api/config, reusing the settings + org we already have.
    config = {
        "mapbox_token":        os.getenv("MAPBOX_TOKEN", ""),
        "needs_onboarding":    org is None,
        "policy_version":      CURRENT_POLICY_VERSION,
        "policy_document_set": CURRENT_DOCUMENT_SET,
    }

    # Org — mirrors GET /api/org/me. Null when no org exists (solo user).
    org_payload = None
    if org:
        members_res = (
            db.table("org_members")
            .select("id, user_id, role")
            .eq("org_id", org["id"])
            .eq("invite_status", "accepted")
            .execute()
        )
        accepted_members = members_res.data or []
        member_count = len(accepted_members)

        my_role = "owner" if org.get("owner_user_id") == user_id else None
        if my_role is None:
            for m in accepted_members:
                if m.get("user_id") == user_id:
                    my_role = m.get("role") or "member"
                    break
            if my_role is None:
                my_role = "member"

        days_remaining = None
        if org.get("trial_ends_at"):
            try:
                trial_end = datetime.fromisoformat(org["trial_ends_at"].replace("Z", "+00:00"))
                delta = trial_end - datetime.now(timezone.utc)
                days_remaining = max(0, delta.days)
            except Exception:
                pass

        my_permissions = _member_permissions(user_id, org)

        org_payload = {
            "id":                         org["id"],
            "name":                       org["name"],
            "plan":                       org["plan"],
            "stripe_subscription_status": org["stripe_subscription_status"],
            "trial_ends_at":              org["trial_ends_at"],
            "days_remaining_in_trial":    days_remaining,
            "member_count":               member_count,
            "member_cap":                 org["member_cap"],
            "domain_lock":                org["domain_lock"],
            "owner_user_id":              org["owner_user_id"],
            "created_at":                 org["created_at"],
            "my_role":                    my_role,
            "my_permissions":             my_permissions,
        }

    return {
        "me":       {"user_id": user_id},
        "config":   config,
        "settings": settings,
        "org":      org_payload,
    }


CURRENT_POLICY_VERSION = "4.2"
CURRENT_DOCUMENT_SET   = "tos+privacy"


def _client_ip(request: Request) -> str | None:
    """Best-effort caller IP. Honors X-Forwarded-For when the request is
    proxied through Cloudflare/Railway, falls back to the direct socket peer.
    Returns None if nothing is available so the column stays NULL rather than
    storing a misleading '127.0.0.1'."""
    fwd = request.headers.get("x-forwarded-for", "")
    if fwd:
        # First entry is the original client per RFC 7239 / de-facto standard.
        first = fwd.split(",")[0].strip()
        if first:
            return first[:64]
    if request.client and request.client.host:
        return request.client.host[:64]
    return None


@app.get("/api/consent/status")
@limiter.limit(GENERAL_LIMIT)
async def consent_status(request: Request, user_id: str = Depends(get_current_user_id)):
    """Return whether the caller has accepted the CURRENT policy version.
    Frontend calls this once on load; if accepted=false it shows the modal."""
    db = get_db()
    res = (
        db.table("user_consents")
        .select("policy_version,accepted_at,locale")
        .eq("user_id",        user_id)
        .eq("document_set",   CURRENT_DOCUMENT_SET)
        .eq("policy_version", CURRENT_POLICY_VERSION)
        .limit(1)
        .execute()
    )
    return {
        "current_version": CURRENT_POLICY_VERSION,
        "document_set":    CURRENT_DOCUMENT_SET,
        "accepted":        bool(res.data),
        "accepted_at":     res.data[0]["accepted_at"] if res.data else None,
        "locale":          res.data[0]["locale"]      if res.data else None,
    }


@app.post("/api/consent/accept")
@limiter.limit(GENERAL_LIMIT)
async def consent_accept(
    request: Request,
    body: ConsentAcceptBody,
    user_id: str = Depends(get_current_user_id),
):
    """Record acceptance of the CURRENT policy version. Idempotent — the unique
    (user_id, policy_version, document_set) constraint means re-clicking Accept
    after a network retry is safe."""
    if body.policy_version != CURRENT_POLICY_VERSION:
        raise HTTPException(
            status_code=409,
            detail=f"Stale policy version. Current is {CURRENT_POLICY_VERSION}.",
        )

    db = get_db()
    db.table("user_consents").upsert(
        {
            "user_id":        user_id,
            "policy_version": CURRENT_POLICY_VERSION,
            "document_set":   CURRENT_DOCUMENT_SET,
            "ip":             _client_ip(request),
            "user_agent":     (request.headers.get("user-agent") or "")[:500],
            "locale":         body.locale or "en",
        },
        on_conflict="user_id,policy_version,document_set",
    ).execute()

    return {"ok": True, "version": CURRENT_POLICY_VERSION}


@app.get("/api/consent/history")
@limiter.limit(GENERAL_LIMIT)
async def consent_history(request: Request, user_id: str = Depends(get_current_user_id)):
    """Return the caller's full consent history (every version they've ever
    accepted, newest first). Powers the audit widget in Settings → Privacy and
    is what we hand back on a GDPR/CCPA data-access request."""
    db = get_db()
    res = (
        db.table("user_consents")
        .select("policy_version,document_set,accepted_at,locale")
        .eq("user_id", user_id)
        .order("accepted_at", desc=True)
        .execute()
    )
    return res.data or []


# ── Messaging ──────────────────────────────────────────────────────────────────

def _build_invoice_html(inv: dict, company_name: str = "", public_url: str = "") -> str:
    """Build a lean notification email body for an invoice.

    Matches the quote email pattern: short intro, 3-line summary (invoice #,
    total, due date), prominent green "View & Pay invoice" CTA linking to
    the public invoice page. Full line items + totals ship as a PDF
    attachment so AP teams can archive the document.
    """
    from html import escape as _esc
    client   = inv.get("client", {}) or {}
    items    = inv.get("lineItems", []) or []
    # Optional lines are add-ons the customer never accepted: excluded here so this
    # document agrees with _invoice_total_cents (the card charge). qty `or 0` matches
    # invSubtotal in the SPA — a line with no quantity is worth nothing, not one unit.
    subtotal = sum(
        (li.get("qty") or 0) * float(li.get("unitPrice", 0) or 0)
        for li in items if not li.get("optional")
    )
    discount = float(inv.get("discount", 0) or 0)
    if inv.get("discountType") == "percent":
        discount = subtotal * discount / 100
    tax_rate = float(inv.get("tax", 0) or 0)
    tax_amt  = (subtotal - discount) * tax_rate / 100
    deposits = float(inv.get("deposits", 0) or 0)
    # max(0, ...) matches invCalcTotal in the SPA. Without it an over-deposited
    # invoice emailed the customer a NEGATIVE amount due while the dashboard
    # showed $0.00 and Stripe charged the $0.50 minimum — three different answers.
    total    = max(0.0, subtotal - discount + tax_amt - deposits)
    currency = "$"

    client_name = (client.get("company") or client.get("name") or "").strip()
    co          = _esc(company_name or "Construction Platform")
    inv_num     = _esc(str(inv.get("invoiceNum", "")))
    due_raw     = inv.get("paymentDue", "") or ""
    due_str     = ""
    if due_raw:
        try:
            from datetime import datetime as _dt
            due_str = _dt.fromisoformat(str(due_raw)[:10]).strftime("%B %d, %Y")
        except Exception:
            due_str = str(due_raw)[:10]

    client_greet  = _esc(client_name) if client_name else "there"
    total_display = f"{currency}{total:,.2f}"
    client_msg    = _esc(inv.get("clientMessage", "") or "")

    summary_rows = f"""
      <tr><td style="padding:6px 0;font-size:13px;color:#6b7280">Invoice</td>
          <td style="padding:6px 0;font-size:14px;color:#111827;font-weight:600;text-align:right">#{inv_num}</td></tr>
      <tr><td style="padding:6px 0;font-size:13px;color:#6b7280">Amount due</td>
          <td style="padding:6px 0;font-size:16px;color:#111827;font-weight:700;text-align:right">{total_display}</td></tr>"""
    if due_str:
        summary_rows += f"""
      <tr><td style="padding:6px 0;font-size:13px;color:#6b7280">Due</td>
          <td style="padding:6px 0;font-size:14px;color:#dc2626;font-weight:600;text-align:right">{_esc(due_str)}</td></tr>"""

    if public_url:
        safe_public = _esc(public_url, quote=True) if public_url.startswith(("https://", "http://")) else "#"
        cta_html = f"""
      <tr><td style="padding:20px 0 8px 0;text-align:center">
        <a href="{safe_public}" style="display:inline-block;background:#0073ea;color:#ffffff;text-decoration:none;padding:14px 32px;border-radius:8px;font-size:15px;font-weight:700">
          View &amp; pay invoice
        </a>
      </td></tr>
      <tr><td style="padding:0 0 4px 0;text-align:center;font-size:12px;color:#6b7280">
        Or open this link: <a href="{safe_public}" style="color:#2563eb;word-break:break-all">{safe_public}</a>
      </td></tr>"""
    else:
        cta_html = """
      <tr><td style="padding:20px 0 0 0;font-size:13px;color:#374151;line-height:1.6">
        A copy of the full invoice is attached to this email. Reply here with any questions about payment.
      </td></tr>"""

    note_html = ""
    if client_msg:
        note_html = f"""
      <tr><td style="padding:16px 0 0 0">
        <div style="padding:14px 16px;background:#f9fafb;border-radius:6px;border:1px solid #e5e7eb;font-size:13px;color:#374151;line-height:1.6">{client_msg}</div>
      </td></tr>"""

    attach_note = """
      <tr><td style="padding:10px 0 0 0;text-align:center;font-size:12px;color:#6b7280">
        A PDF copy of this invoice is attached for your records.
      </td></tr>"""

    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Invoice #{inv_num} from {co}</title></head>
<body style="margin:0;padding:24px;background:#f3f4f6;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,'Helvetica Neue',Arial,sans-serif;color:#111827">
<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" style="max-width:560px;margin:0 auto;background:#ffffff;border:1px solid #e5e7eb;border-radius:10px">
  <tr><td style="padding:24px 28px 8px 28px">
    <div style="font-size:13px;font-weight:700;color:#6b7280;letter-spacing:.04em;text-transform:uppercase;margin-bottom:6px">{co}</div>
    <h1 style="margin:0 0 6px 0;font-size:20px;font-weight:700;color:#111827">Your invoice is ready</h1>
    <p style="margin:0;font-size:14px;line-height:1.55;color:#374151">Hi {client_greet}, thanks for your business. Click below to view the full invoice and pay online. A PDF copy is attached for your records.</p>
  </td></tr>
  <tr><td style="padding:16px 28px 0 28px">
    <table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" style="border-top:1px solid #e5e7eb;border-bottom:1px solid #e5e7eb;margin-top:8px">
      {summary_rows}
    </table>
  </td></tr>
  <tr><td style="padding:8px 28px 24px 28px">
    <table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%">
      {cta_html}
      {attach_note}
      {note_html}
    </table>
  </td></tr>
  <tr><td style="padding:14px 28px;background:#f9fafb;border-top:1px solid #e5e7eb;border-radius:0 0 10px 10px;text-align:center;font-size:11px;color:#9ca3af">
    Sent by {co} via Construction Platform.
  </td></tr>
</table>
</body>
</html>"""


def _build_invoice_text(inv: dict, company_name: str = "", public_url: str = "") -> str:
    """Plain-text alternative for the invoice email. Multipart improves deliverability."""
    client   = inv.get("client", {}) or {}
    items    = inv.get("lineItems", []) or []
    # Optional lines are add-ons the customer never accepted: excluded here so this
    # document agrees with _invoice_total_cents (the card charge). qty `or 0` matches
    # invSubtotal in the SPA — a line with no quantity is worth nothing, not one unit.
    subtotal = sum(
        (li.get("qty") or 0) * float(li.get("unitPrice", 0) or 0)
        for li in items if not li.get("optional")
    )
    discount = float(inv.get("discount", 0) or 0)
    if inv.get("discountType") == "percent":
        discount = subtotal * discount / 100
    tax_rate = float(inv.get("tax", 0) or 0)
    tax_amt  = (subtotal - discount) * tax_rate / 100
    deposits = float(inv.get("deposits", 0) or 0)
    # max(0, ...) matches invCalcTotal in the SPA. Without it an over-deposited
    # invoice emailed the customer a NEGATIVE amount due while the dashboard
    # showed $0.00 and Stripe charged the $0.50 minimum — three different answers.
    total    = max(0.0, subtotal - discount + tax_amt - deposits)
    currency = "$"

    co    = company_name or "Construction Platform"
    greet = (client.get("company") or client.get("name") or "there").strip()
    due_raw = inv.get("paymentDue", "") or ""
    due_str = ""
    if due_raw:
        try:
            from datetime import datetime as _dt
            due_str = _dt.fromisoformat(str(due_raw)[:10]).strftime("%B %d, %Y")
        except Exception:
            due_str = str(due_raw)[:10]

    lines = [
        f"Hi {greet},",
        "",
        f"{co} has sent you Invoice #{inv.get('invoiceNum', '')}.",
        "",
        f"Amount due: {currency}{total:,.2f}",
    ]
    if due_str:
        lines.append(f"Due: {due_str}")
    lines.append("")
    if public_url:
        lines.append("View and pay online:")
        lines.append(public_url)
    else:
        lines.append("A PDF copy of the invoice is attached. Reply here with any questions about payment.")
    if inv.get("clientMessage"):
        lines.append("")
        lines.append(str(inv["clientMessage"]).strip())
    lines.append("")
    lines.append(f"— {co}")
    return "\n".join(lines)


def _build_invoice_pdf(inv: dict, company: dict | None = None) -> bytes:
    """Render a printable PDF copy of the invoice using ReportLab.

    Attached to outgoing invoice emails so clients and their AP teams have a
    self-contained document they can archive, alongside the link to the hosted
    payment page. Layout intentionally mirrors the dashboard's print view:
    header (company + INVOICE label), bill-to / details blocks, line-items
    table, totals, optional notes. No external assets — all stock fonts.
    """
    import io as _io
    from reportlab.lib.pagesizes import LETTER
    from reportlab.lib import colors as _rlc
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import inch
    from reportlab.platypus import (
        SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, KeepTogether,
    )

    company = company or {}
    client    = inv.get("client", {}) or {}
    items     = inv.get("lineItems", []) or []
    # Optional lines excluded — see _build_invoice_html.
    subtotal  = sum(
        (li.get("qty") or 0) * float(li.get("unitPrice", 0) or 0)
        for li in items if not li.get("optional")
    )
    discount  = float(inv.get("discount", 0) or 0)
    if inv.get("discountType") == "percent":
        discount = subtotal * discount / 100
    tax_rate  = float(inv.get("tax", 0) or 0)
    tax_amt   = (subtotal - discount) * tax_rate / 100
    deposits  = float(inv.get("deposits", 0) or 0)
    # See the note in _build_invoice_html — the SPA clamps, this did not.
    total     = max(0.0, subtotal - discount + tax_amt - deposits)
    cur       = "$"

    buf = _io.BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=LETTER,
        leftMargin=0.6 * inch, rightMargin=0.6 * inch,
        topMargin=0.6 * inch, bottomMargin=0.6 * inch,
        title=f"Invoice #{inv.get('invoiceNum', '')}",
        author=company.get("name", "Construction Platform"),
    )
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(name="RightSmall", parent=styles["Normal"], alignment=2, fontSize=9, textColor=_rlc.HexColor("#374151")))
    styles.add(ParagraphStyle(name="LeftSmall",  parent=styles["Normal"], alignment=0, fontSize=9, textColor=_rlc.HexColor("#374151")))
    styles.add(ParagraphStyle(name="H1Brand",    parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=22, textColor=_rlc.HexColor("#0073ea")))
    styles.add(ParagraphStyle(name="Label",      parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=8,  textColor=_rlc.HexColor("#6b7280"), spaceAfter=2))
    styles.add(ParagraphStyle(name="Value",      parent=styles["Normal"], fontSize=10, textColor=_rlc.HexColor("#111827"), spaceAfter=1))

    from html import escape as _esc
    elements = []

    # Header: company name + INVOICE label side by side
    co_name = company.get("name") or "Construction Platform"
    co_addr_lines = [company.get("address", ""), " ".join(x for x in [company.get("city", ""), company.get("state", ""), company.get("zip", "")] if x).strip(), company.get("email", ""), company.get("phone", ""), company.get("website", "")]
    co_html = f"<b>{_esc(co_name)}</b><br/>" + "<br/>".join(_esc(x) for x in co_addr_lines if x)
    header_right = (
        f"<para align=right><font size=20 color='#0073ea'><b>INVOICE</b></font><br/>"
        f"<font size=10 color='#111827'>#{_esc(str(inv.get('invoiceNum', '')))}</font></para>"
    )
    header_tbl = Table(
        [[Paragraph(co_html, styles["Normal"]), Paragraph(header_right, styles["Normal"])]],
        colWidths=[4.0 * inch, 3.2 * inch],
    )
    header_tbl.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 14),
    ]))
    elements.append(header_tbl)
    elements.append(Spacer(1, 6))

    # Bill-to / details row
    bill_lines = [
        f"<b>{_esc(client.get('company') or client.get('name', ''))}</b>",
        _esc(client.get("name", "")) if client.get("company") else "",
        _esc(client.get("email", "")),
        _esc(client.get("billingAddress", "")).replace("\n", "<br/>"),
    ]
    bill_html = "<br/>".join(x for x in bill_lines if x)

    def _fmt_date(s):
        return _esc(str(s or ""))

    meta_rows = []
    if inv.get("issuedDate"):   meta_rows.append(("Issued",  _fmt_date(inv.get("issuedDate"))))
    if inv.get("paymentDue"):   meta_rows.append(("Due",     _fmt_date(inv.get("paymentDue"))))
    if inv.get("salesperson"):  meta_rows.append(("Contact", _esc(str(inv.get("salesperson")))))
    meta_html = "<br/>".join(f"<font color='#6b7280'>{k}:</font> {v}" for k, v in meta_rows)

    info_tbl = Table(
        [[
            Paragraph("<font size=8 color='#6b7280'><b>BILLED TO</b></font><br/>" + bill_html, styles["Normal"]),
            Paragraph("<para align=right><font size=8 color='#6b7280'><b>DETAILS</b></font><br/>" + meta_html + "</para>", styles["Normal"]),
        ]],
        colWidths=[4.0 * inch, 3.2 * inch],
    )
    info_tbl.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 16),
    ]))
    elements.append(info_tbl)

    if inv.get("subject"):
        elements.append(Paragraph(f"<b>{_esc(inv['subject'])}</b>", styles["Normal"]))
        elements.append(Spacer(1, 8))

    # Line items
    table_rows = [["Item", "Description", "Qty", "Unit", "Total"]]
    for li in items:
        if li.get("optional"):
            continue          # not billed, so it does not belong on the bill
        qty   = li.get("qty") or 0
        price = float(li.get("unitPrice", 0) or 0)
        table_rows.append([
            Paragraph(_esc(li.get("name", "")), styles["Normal"]),
            Paragraph(_esc(li.get("description", "")), styles["Normal"]),
            str(qty),
            f"{cur}{price:,.2f}",
            f"{cur}{qty * price:,.2f}",
        ])
    items_tbl = Table(table_rows, colWidths=[1.7 * inch, 2.6 * inch, 0.5 * inch, 1.0 * inch, 1.0 * inch], repeatRows=1)
    items_tbl.setStyle(TableStyle([
        ("BACKGROUND",  (0, 0), (-1, 0), _rlc.HexColor("#f3f4f6")),
        ("TEXTCOLOR",   (0, 0), (-1, 0), _rlc.HexColor("#374151")),
        ("FONTNAME",    (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE",    (0, 0), (-1, -1), 9),
        ("ALIGN",       (2, 0), (-1, -1), "RIGHT"),
        ("VALIGN",      (0, 0), (-1, -1), "TOP"),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING",  (0, 0), (-1, -1), 6),
        ("LINEBELOW",   (0, 0), (-1, 0), 0.5, _rlc.HexColor("#d1d5db")),
        ("LINEBELOW",   (0, 1), (-1, -1), 0.25, _rlc.HexColor("#e5e7eb")),
    ]))
    elements.append(items_tbl)
    elements.append(Spacer(1, 10))

    # Totals block — right-aligned
    tot_rows = [["Subtotal", f"{cur}{subtotal:,.2f}"]]
    if discount: tot_rows.append(["Discount", f"-{cur}{discount:,.2f}"])
    if tax_rate: tot_rows.append([f"Tax ({tax_rate}%)", f"{cur}{tax_amt:,.2f}"])
    if deposits: tot_rows.append(["Deposit", f"-{cur}{deposits:,.2f}"])
    tot_rows.append(["Total Due", f"{cur}{total:,.2f}"])

    tot_tbl = Table(tot_rows, colWidths=[1.3 * inch, 1.3 * inch], hAlign="RIGHT")
    tot_tbl.setStyle(TableStyle([
        ("FONTSIZE",  (0, 0), (-1, -2), 9),
        ("TEXTCOLOR", (0, 0), (-1, -2), _rlc.HexColor("#6b7280")),
        ("FONTSIZE",  (0, -1), (-1, -1), 11),
        ("FONTNAME",  (0, -1), (-1, -1), "Helvetica-Bold"),
        ("TEXTCOLOR", (0, -1), (-1, -1), _rlc.HexColor("#111827")),
        ("LINEABOVE", (0, -1), (-1, -1), 1.2, _rlc.HexColor("#111827")),
        ("ALIGN",     (1, 0), (1, -1), "RIGHT"),
        ("TOPPADDING",    (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))
    elements.append(tot_tbl)

    if inv.get("clientMessage"):
        elements.append(Spacer(1, 16))
        elements.append(Paragraph(f"<font size=8 color='#6b7280'><b>MESSAGE</b></font>", styles["Normal"]))
        elements.append(Paragraph(_esc(inv.get("clientMessage", "")).replace("\n", "<br/>"), styles["Normal"]))

    if inv.get("contractNote"):
        elements.append(Spacer(1, 12))
        elements.append(Paragraph(f"<font size=8 color='#9ca3af'>{_esc(inv.get('contractNote', '')).replace(chr(10), '<br/>')}</font>", styles["Normal"]))

    doc.build(elements)
    return buf.getvalue()


def _build_quote_html(quote: dict, company_name: str = "", public_url: str = "") -> str:
    """Build a lean, link-centric HTML email body for a quote.

    The email is intentionally a short notification — it tells the client they
    have a quote ready, shows a few summary fields (quote #, total, expiration)
    and a prominent CTA that opens the public quote page where they can review
    every line item and sign. The full line-item breakdown is NOT inlined in
    the email to keep the body short, reduce spam-score weight, and push the
    client to the signed/tracked experience on quote.html.

    If no public_url is available (legacy quote without a token), we fall
    back to a similar layout but omit the button and invite a reply instead.
    """
    from html import escape as _esc
    client   = quote.get("client", {})
    items    = quote.get("lineItems", [])
    # Optional lines are add-ons the client has NOT accepted. Excluded from the
    # emailed total so it matches the public quote page, the SPA, the PDF and the
    # eventual bill. Reported separately below so the client still learns they are
    # on offer — this email renders no line items, so a silent exclusion would be
    # invisible. qty uses `or 0` (not `or 1`) to match quoteSubtotal in the SPA:
    # a line with no quantity is worth nothing, not one unit.
    subtotal = sum(
        (li.get("qty") or 0) * float(li.get("unitPrice", 0) or 0)
        for li in items if not li.get("optional")
    )
    optional_total = sum(
        (li.get("qty") or 0) * float(li.get("unitPrice", 0) or 0)
        for li in items if li.get("optional")
    )
    discount = float(quote.get("discount", 0) or 0)
    if quote.get("discountType") == "percent":
        discount = subtotal * discount / 100
    tax_pct = float(quote.get("tax", 0) or 0)
    # Net of discount — matches quoteCalcTotal / invCalcTotal in the SPA, the
    # public quote page, and _invoice_total_cents (what Stripe actually charges).
    # Dormant while converted quotes carried tax 0; estimate->quote now sets a
    # real blended rate, so a gross calculation here would email the client a
    # total higher than every other surface, including the bill.
    tax_amt = (subtotal - discount) * tax_pct / 100
    total   = max(0.0, subtotal - discount + tax_amt)

    client_name = (client.get("company") or client.get("name") or "").strip()
    currency    = _esc(quote.get("currency", "$"))
    co          = _esc(company_name or "Construction Platform")
    quote_num   = _esc(str(quote.get("quoteNum", "")))
    title       = _esc(quote.get("title", "") or "")
    expires_at  = quote.get("expiresAt", "")
    expires_str = ""
    if expires_at:
        try:
            from datetime import datetime as _dt
            expires_str = _dt.fromisoformat(expires_at[:10]).strftime("%B %d, %Y")
        except Exception:
            expires_str = expires_at[:10]
    # Both reach the HTML: the date as text, the link inside href and as text.
    expires_str = _esc(str(expires_str))
    public_url  = _esc(public_url or "", quote=True)

    client_msg    = _esc(quote.get("clientMessage", "") or "")
    client_greet  = _esc(client_name) if client_name else "there"
    total_display = f"{currency}{total:,.2f}"

    summary_rows = ""
    summary_rows += f"""
      <tr><td style="padding:6px 0;font-size:13px;color:#6b7280">Quote</td>
          <td style="padding:6px 0;font-size:14px;color:#111827;font-weight:600;text-align:right">#{quote_num}{f' &mdash; {title}' if title else ''}</td></tr>"""
    summary_rows += f"""
      <tr><td style="padding:6px 0;font-size:13px;color:#6b7280">Total</td>
          <td style="padding:6px 0;font-size:16px;color:#111827;font-weight:700;text-align:right">{total_display}</td></tr>"""
    if optional_total > 0:
        summary_rows += f"""
      <tr><td style="padding:6px 0;font-size:13px;color:#6b7280">Optional add-ons available</td>
          <td style="padding:6px 0;font-size:14px;color:#6b7280;font-weight:600;text-align:right">{currency}{optional_total:,.2f}</td></tr>
      <tr><td colspan="2" style="padding:0 0 6px 0;font-size:12px;color:#9ca3af">Not included in the total above &mdash; see the quote for details.</td></tr>"""
    if expires_str:
        summary_rows += f"""
      <tr><td style="padding:6px 0;font-size:13px;color:#6b7280">Valid until</td>
          <td style="padding:6px 0;font-size:14px;color:#dc2626;font-weight:600;text-align:right">{expires_str}</td></tr>"""

    if public_url:
        cta_html = f"""
      <tr><td style="padding:20px 0 8px 0;text-align:center">
        <a href="{public_url}" style="display:inline-block;background:#16a34a;color:#ffffff;text-decoration:none;padding:14px 32px;border-radius:8px;font-size:15px;font-weight:700">
          Review and sign quote
        </a>
      </td></tr>
      <tr><td style="padding:0 0 4px 0;text-align:center;font-size:12px;color:#6b7280">
        Or open this link: <a href="{public_url}" style="color:#2563eb;word-break:break-all">{public_url}</a>
      </td></tr>"""
    else:
        cta_html = """
      <tr><td style="padding:20px 0 0 0;font-size:13px;color:#374151;line-height:1.6">
        To approve this quote or request changes, please reply to this email.
      </td></tr>"""

    note_html = ""
    if client_msg:
        note_html = f"""
      <tr><td style="padding:16px 0 0 0">
        <div style="padding:14px 16px;background:#f9fafb;border-radius:6px;border:1px solid #e5e7eb;font-size:13px;color:#374151;line-height:1.6">{client_msg}</div>
      </td></tr>"""

    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Quote #{quote_num} from {co}</title></head>
<body style="margin:0;padding:24px;background:#f3f4f6;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,'Helvetica Neue',Arial,sans-serif;color:#111827">
<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" style="max-width:560px;margin:0 auto;background:#ffffff;border:1px solid #e5e7eb;border-radius:10px">
  <tr><td style="padding:24px 28px 8px 28px">
    <div style="font-size:13px;font-weight:700;color:#6b7280;letter-spacing:.04em;text-transform:uppercase;margin-bottom:6px">{co}</div>
    <h1 style="margin:0 0 6px 0;font-size:20px;font-weight:700;color:#111827">You have a new quote ready to review</h1>
    <p style="margin:0;font-size:14px;line-height:1.55;color:#374151">Hi {client_greet}, thank you for the opportunity. Click the button below to review the full details and sign the quote online.</p>
  </td></tr>
  <tr><td style="padding:16px 28px 0 28px">
    <table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" style="border-top:1px solid #e5e7eb;border-bottom:1px solid #e5e7eb;margin-top:8px">
      {summary_rows}
    </table>
  </td></tr>
  <tr><td style="padding:8px 28px 24px 28px">
    <table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%">
      {cta_html}
      {note_html}
    </table>
  </td></tr>
  <tr><td style="padding:14px 28px;background:#f9fafb;border-top:1px solid #e5e7eb;border-radius:0 0 10px 10px;text-align:center;font-size:11px;color:#9ca3af">
    Sent by {co} via Construction Platform.
  </td></tr>
</table>
</body>
</html>"""


def _company_from_settings(user_settings: dict) -> dict:
    """Build the company dict used by invoice PDF rendering from user_settings."""
    us = user_settings or {}
    return {
        "name":    us.get("companyName", ""),
        "logo":    us.get("companyLogo", ""),
        "email":   us.get("companyEmail", ""),
        "phone":   us.get("companyPhone", ""),
        "address": us.get("companyAddress", ""),
        "city":    us.get("companyCity", ""),
        "state":   us.get("companyState", ""),
        "zip":     us.get("companyZip", ""),
        "website": us.get("companyWebsite", ""),
    }


def _require_same_company(row: dict, org: dict | None) -> None:
    """A company's record is emailed only by someone IN that company now. A
    member removed from it still owns the rows they made (user_id) and passes
    the solo-user checks, so without this they could email as the company,
    through its sender. 404, as for any record the caller can't see."""
    oid = row.get("org_id")
    if oid and not (org and org.get("id") == oid):
        raise HTTPException(status_code=404, detail="Not found")


def _business_owner_id(row: dict, org: dict | None) -> str:
    """Whose settings speak for a stored record: the company owner's when the
    record belongs to the caller's company (what every teammate's screen
    shows), else the record owner's. Call _require_same_company first; this
    never reads another company's owner."""
    oid = row.get("org_id")
    if oid and org and org.get("id") == oid and org.get("owner_user_id"):
        return org["owner_user_id"]
    return row.get("user_id")


def _settings_of(user_id: str) -> dict:
    res = get_db().table("user_settings").select("data").eq("user_id", user_id).execute()
    data = res.data[0]["data"] if res.data else {}
    return data if isinstance(data, dict) else {}


def _stored_doc_for_email(table: str, record_id: str, user_id: str, org: dict | None,
                          expect_to: Any = None) -> tuple[dict, dict, str, str]:
    """
    """
    require_safe_id(record_id, "id")
    _assert_can_write(table, user_id, org, "edit")
    row = _get_one_org_aware(table, record_id, user_id, org["id"] if org else None)
    _require_same_company(row, org)
    data = row.get("data") if isinstance(row.get("data"), dict) else {}
    if table == "invoices" and (row.get("status") == "cancelled" or data.get("status") == "cancelled"):
        raise HTTPException(status_code=409, detail="This invoice is cancelled, so it can't be emailed")
    client = data.get("client") if isinstance(data.get("client"), dict) else {}
    to_email = str(client.get("email") or "").strip()
    if not to_email:
        raise HTTPException(status_code=422, detail="The client on this record has no email address")
    if isinstance(expect_to, str) and expect_to.strip() and expect_to.strip().lower() != to_email.lower():
        raise HTTPException(status_code=412, detail="The client's email address changed. Nothing was sent.")
    token = str(row.get("public_token") or "").strip()
    if not _re.fullmatch(r"[0-9a-fA-F]{16,128}", token):
        token = ""
    return row, data, to_email, token


def _build_quote_text(quote: dict, company_name: str = "", public_url: str = "") -> str:
    """Plain-text alternative for the quote email. Multipart improves deliverability."""
    client   = quote.get("client", {})
    items    = quote.get("lineItems", [])
    # Optional lines excluded from the total, reported separately — see the
    # matching comment in _build_quote_html.
    subtotal = sum(
        (li.get("qty") or 0) * float(li.get("unitPrice", 0) or 0)
        for li in items if not li.get("optional")
    )
    optional_total = sum(
        (li.get("qty") or 0) * float(li.get("unitPrice", 0) or 0)
        for li in items if li.get("optional")
    )
    discount = float(quote.get("discount", 0) or 0)
    if quote.get("discountType") == "percent":
        discount = subtotal * discount / 100
    tax_pct = float(quote.get("tax", 0) or 0)
    # Net of discount — matches quoteCalcTotal / invCalcTotal in the SPA, the
    # public quote page, and _invoice_total_cents (what Stripe actually charges).
    # Dormant while converted quotes carried tax 0; estimate->quote now sets a
    # real blended rate, so a gross calculation here would email the client a
    # total higher than every other surface, including the bill.
    tax_amt = (subtotal - discount) * tax_pct / 100
    total   = max(0.0, subtotal - discount + tax_amt)
    currency = quote.get("currency", "$")
    co = company_name or "Construction Platform"
    client_name = (client.get("company") or client.get("name") or "").strip()
    greet = client_name or "there"
    quote_num = str(quote.get("quoteNum", ""))
    title = quote.get("title", "") or ""
    expires_at = quote.get("expiresAt", "")
    expires_str = ""
    if expires_at:
        try:
            from datetime import datetime as _dt
            expires_str = _dt.fromisoformat(expires_at[:10]).strftime("%B %d, %Y")
        except Exception:
            expires_str = expires_at[:10]

    lines = []
    lines.append(f"Hi {greet},")
    lines.append("")
    lines.append(f"{co} has sent you a new quote ready for review.")
    lines.append("")
    lines.append(f"Quote: #{quote_num}" + (f" — {title}" if title else ""))
    lines.append(f"Total: {currency}{total:,.2f}")
    if optional_total > 0:
        lines.append(f"Optional add-ons available: {currency}{optional_total:,.2f} (not included in the total above)")
    if expires_str:
        lines.append(f"Valid until: {expires_str}")
    lines.append("")
    if public_url:
        lines.append("Review the full quote and sign online:")
        lines.append(public_url)
    else:
        lines.append("To approve this quote or request changes, please reply to this email.")
    client_msg = (quote.get("clientMessage") or "").strip()
    if client_msg:
        lines.append("")
        lines.append(client_msg)
    lines.append("")
    lines.append(f"— {co}")
    return "\n".join(lines)


def _resolve_resend_config(user_settings: dict) -> tuple[str, str, bool]:
    """
    Pick which Resend credentials to use for an outbound email.


    """
    user_key  = (user_settings.get("resendApiKey")    or "").strip()
    user_from = (user_settings.get("resendFromEmail") or "").strip()
    if user_key and user_from:
        return user_key, user_from, True
    platform_from = os.getenv("RESEND_FROM_EMAIL", "onboarding@resend.dev")
    return os.getenv("RESEND_API_KEY", "").strip(), platform_from, False


_RECEIPT_I18N = {
    "en": {
        "html_lang": "en",
        "subject": "Payment Receipt — Invoice #{num} ({co})",
        "heading": "Payment Received",
        "receipt_for": "Receipt for Invoice #{num}",
        "thanks": "Thank you, {name}!",
        "intro": "Your payment has been received and this receipt confirms the transaction below.",
        "amount": "Amount Received",
        "method": "Payment Method",
        "txn": "Transaction ID",
        "reference": "Reference",
        "date": "Date Paid",
        "inv_num": "Invoice Number",
        "inv_total": "Invoice Total",
        "balance": "Balance on this invoice",
        "installment": "Payment {n} of {of}",
        "billed_to": "Billed To",
        "items": "ITEMS",
        "more_items": "…and {n} more item(s)",
        "footer": "This is a receipt from {co}, sent with Construction Platform. Please keep it for your records.",
        "valued": "Valued Customer",
        "m_stripe": "Card (Stripe)", "m_paypal": "PayPal", "m_cash": "Cash", "m_check": "Check",
        "m_bank": "Bank transfer", "m_zelle": "Zelle", "m_card": "Card", "m_other": "Other",
        "months": ["January", "February", "March", "April", "May", "June", "July",
                   "August", "September", "October", "November", "December"],
        "date_fmt": "{month} {day}, {year}",
    },
    "es": {
        "html_lang": "es",
        "subject": "Recibo de pago — Factura #{num} ({co})",
        "heading": "Pago recibido",
        "receipt_for": "Recibo de la factura #{num}",
        "thanks": "¡Gracias, {name}!",
        "intro": "Recibimos su pago. Este recibo confirma la transacción que aparece abajo.",
        "amount": "Monto recibido",
        "method": "Forma de pago",
        "txn": "ID de transacción",
        "reference": "Referencia",
        "date": "Fecha de pago",
        "inv_num": "Número de factura",
        "inv_total": "Total de la factura",
        "balance": "Saldo de esta factura",
        "installment": "Pago {n} de {of}",
        "billed_to": "Facturado a",
        "items": "CONCEPTOS",
        "more_items": "…y {n} concepto(s) más",
        "footer": "Este es un recibo de {co}, enviado con Construction Platform. Consérvelo para sus registros.",
        "valued": "Cliente",
        "m_stripe": "Tarjeta (Stripe)", "m_paypal": "PayPal", "m_cash": "Efectivo", "m_check": "Cheque",
        "m_bank": "Transferencia bancaria", "m_zelle": "Zelle", "m_card": "Tarjeta", "m_other": "Otro",
        "months": ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio",
                   "agosto", "septiembre", "octubre", "noviembre", "diciembre"],
        "date_fmt": "{day} de {month} de {year}",
    },
}

# The only payment methods an invoice may carry. `stripe` and `paypal` are
# written by the webhooks; the rest are what a contractor can pick by hand.
_RECEIPT_METHODS = ("stripe", "paypal", "cash", "check", "bank", "zelle", "card", "other")


def _receipt_lang(inv: dict, lang: str | None = None) -> str:
    """The language a receipt is written in: an explicit one, else the client's."""
    v = str(lang or "").strip().lower()
    if v in _RECEIPT_I18N:
        return v
    client = (inv or {}).get("client") or {}
    v = str(client.get("msgLang") or "").strip().lower() if isinstance(client, dict) else ""
    return v if v in _RECEIPT_I18N else "en"


def _receipt_msg(lang: str, key: str):
    table = _RECEIPT_I18N.get(lang) or _RECEIPT_I18N["en"]
    v = table.get(key)
    return v if v else _RECEIPT_I18N["en"].get(key, "")


def _receipt_date(paid_at: str, lang: str, with_time: bool) -> str:
    """A paid date for a receipt. A processor payment has a real time, shown in
    UTC. A payment recorded by hand has only a day (stored as that day's local
    noon), so no time is printed for it."""
    import datetime as _dt
    try:
        dt_obj = _dt.datetime.fromisoformat(str(paid_at).replace("Z", "+00:00"))
    except Exception:
        return ""
    out = _receipt_msg(lang, "date_fmt").format(
        month=_receipt_msg(lang, "months")[dt_obj.month - 1], day=dt_obj.day, year=dt_obj.year)
    if with_time:
        out += dt_obj.strftime(" · %H:%M UTC")
    return out


def _build_receipt_html(
    inv: dict,
    payment_method: str,
    transaction_id: str,
    amount_paid: float,
    paid_at: str,
    company_name: str,
    owner_copy: bool = False,
    lang: str = "en",
) -> str:
    """Build a styled HTML receipt email (client copy or owner copy).

    """
    from html import escape as _esc
    from money import invoice_total as _inv_total
    if owner_copy or lang not in _RECEIPT_I18N:
        lang = "en"
    L = lambda k: _receipt_msg(lang, k)
    client      = inv.get("client") or {}
    if not isinstance(client, dict):
        client = {}
    client_name = _esc(str(client.get("company") or client.get("name") or L("valued")))
    inv_num     = _esc(str(inv.get("invoiceNum", "")))
    co_name     = _esc(str(company_name or ""))
    currency    = "$"
    row_css     = "border-top:1px solid #e8ecf0"

    method = str(payment_method or "").strip().lower()
    processor = method in ("stripe", "paypal")
    paid_str = _esc(_receipt_date(paid_at, lang, with_time=processor) or str(paid_at or "—"))

    def _row(label: str, value_html: str, value_css: str = "color:#374151;font-size:13px") -> str:
        return (f"<tr style='{row_css}'><td style='padding:8px 0;color:#6b7280;font-size:13px'>{_esc(label)}</td>"
                f"<td style='padding:8px 0;{value_css};text-align:right'>{value_html}</td></tr>")

    # An unknown or missing method prints no line. It used to read "PayPal".
    method_row = ""
    if method in _RECEIPT_METHODS:
        method_row = _row(L("method"), _esc(L("m_" + method)), "font-weight:600;color:#374151;font-size:13px")
    ref_row = ""
    ref = str(transaction_id or "").strip()
    if ref:
        ref_row = _row(L("txn") if processor else L("reference"), _esc(ref),
                       "color:#374151;font-size:11px;font-family:monospace;word-break:break-all")

    try:
        total = float(_inv_total(inv))
    except Exception:
        total = 0.0
    try:
        amount_paid = float(amount_paid or 0)
    except (TypeError, ValueError):
        amount_paid = 0.0
    balance = max(0.0, round(total - amount_paid, 2))
    total_rows = ""
    if total > 0:
        total_rows = (_row(L("inv_total"), f"{currency}{total:,.2f}")
                      + _row(L("balance"), f"{currency}{balance:,.2f}", "font-weight:600;color:#374151;font-size:13px"))

    inst_row = ""
    inst = inv.get("installment")
    if isinstance(inst, dict):
        try:
            n, of = int(inst.get("index")), int(inst.get("of"))
            if 1 <= n <= of:
                inst_row = (f"<tr style='{row_css}'><td colspan='2' style='padding:8px 0;color:#374151;"
                            f"font-size:13px;font-weight:600'>{_esc(L('installment').format(n=n, of=of))}</td></tr>")
        except (TypeError, ValueError):
            pass

    billed_row = _row(L("billed_to"), client_name) if client_name and not owner_copy else ""

    # Owner-copy banner
    owner_banner = ""
    if owner_copy:
        owner_banner = f"""
  <div style="background:#fff3cd;border-left:4px solid #f59e0b;padding:14px 24px;font-size:13px;color:#92400e;font-weight:600">
    💰 Payment received from {client_name} — Invoice #{inv_num}
  </div>"""

    # Line items summary (compact)
    items = [li for li in (inv.get("lineItems") or []) if isinstance(li, dict) and not li.get("optional")]
    item_rows = ""
    for li in items[:6]:                         # cap at 6 lines in receipt
        qty = li.get("qty") or 0
        try:
            price = float(li.get("unitPrice", 0) or 0)
        except (TypeError, ValueError):
            price = 0.0
        item_rows += f"""
          <tr>
            <td style="padding:7px 0;color:#374151;font-size:13px">{_esc(str(li.get('name','') or ''))}</td>
            <td style="padding:7px 0;color:#6b7280;font-size:13px;text-align:right">{_esc(str(qty))} × {currency}{price:,.2f}</td>
          </tr>"""
    if len(items) > 6:
        item_rows += f"""
          <tr><td colspan="2" style="padding:7px 0;color:#9ca3af;font-size:12px">
            {_esc(L('more_items').format(n=len(items)-6))}
          </td></tr>"""

    items_section = ""
    if item_rows:
        items_section = f"""
    <div style="margin:24px 0 0">
      <div style="font-size:11px;font-weight:700;color:#9ca3af;letter-spacing:.06em;margin-bottom:8px">{_esc(L('items'))}</div>
      <table style="width:100%;border-collapse:collapse">
        <tbody>{item_rows}</tbody>
      </table>
    </div>"""

    greeting = ""
    if not owner_copy:
        greeting = (f"<p style='font-size:16px;font-weight:600;color:#111;margin:0 0 24px'>{_esc(L('thanks')).replace('{name}', client_name)}</p>"
                    f"<p style='color:#6b7280;font-size:14px;margin:0 0 28px'>{_esc(L('intro'))}</p>")
    salesperson = ""
    if inv.get("salesperson"):
        salesperson = f"<div style='font-size:12px;color:#9ca3af;margin-top:4px'>{_esc(str(inv.get('salesperson','')))}</div>"

    return f"""<!DOCTYPE html><html lang="{L('html_lang')}"><head><meta charset="UTF-8"></head>
<body style="margin:0;padding:0;background:#f3f4f6;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif">
<div style="max-width:600px;margin:40px auto;background:#fff;border-radius:12px;overflow:hidden;box-shadow:0 4px 24px rgba(0,0,0,.08)">

  <!-- Header -->
  <div style="background:#16a34a;padding:28px 36px">
    <div style="color:#fff;font-size:20px;font-weight:800">✓ {_esc(L('heading'))}</div>
    <div style="color:rgba(255,255,255,.85);font-size:13px;margin-top:4px">{co_name}</div>
    <div style="color:#fff;font-size:13px;font-weight:600;margin-top:10px">{_esc(L('receipt_for')).replace('{num}', inv_num)}</div>
  </div>

  {owner_banner}

  <!-- Body -->
  <div style="padding:32px 36px">
    {greeting}

    <!-- Receipt details card -->
    <div style="background:#f9fafb;border-radius:10px;padding:20px 24px;margin-bottom:8px">
      <table style="width:100%;border-collapse:collapse">
        <tr>
          <td style="padding:8px 0;color:#6b7280;font-size:13px;width:50%">{_esc(L('amount'))}</td>
          <td style="padding:8px 0;font-weight:800;font-size:20px;color:#16a34a;text-align:right">{currency}{amount_paid:,.2f}</td>
        </tr>
        {inst_row}
        {_row(L('date'), paid_str)}
        {method_row}
        {ref_row}
        {_row(L('inv_num'), '#' + inv_num, 'font-weight:600;color:#374151;font-size:13px')}
        {total_rows}
        {billed_row}
      </table>
    </div>

    {items_section}
  </div>

  <!-- Footer -->
  <div style="background:#f9fafb;padding:20px 36px;border-top:1px solid #e8ecf0">
    <div style="font-size:13px;font-weight:700;color:#374151">{co_name}</div>
    {salesperson}
    <div style="margin-top:12px;font-size:11px;color:#9ca3af">
      {_esc(L('footer')).replace('{co}', co_name or 'Construction Platform')}
    </div>
  </div>

</div>
</body></html>"""


# ── Webhook idempotency ──────────────────────────────────────────────────────
# Stripe/PayPal retry webhooks aggressively on timeout or non-2xx. Without
# dedup, a retried invoice.paid or checkout.session.completed re-runs side-
# effects: duplicate receipts emailed, plan double-applied, sub_status set
# repeatedly. We record the provider's event id in processed_webhook_events
# (schema.sql) and short-circuit on INSERT conflict. Returns True when the
# caller should proceed, False when the event was already processed.

def _webhook_event_seen(db, event_id: str, source: str) -> bool:
    """Record a webhook event id; return True if this id was already processed.

    Uses ON CONFLICT DO NOTHING semantics — the first caller inserts and gets
    data back, retries collide on the primary key and get empty data. Any DB
    error falls through as "not seen" so we fail open on idempotency but still
    honor the signature check that already ran upstream.
    """
    if not event_id:
        return False
    try:
        res = (
            db.table("processed_webhook_events")
            .insert({"event_id": event_id, "source": source})
            .execute()
        )
        # Supabase returns the inserted row in .data; empty means conflict-skipped
        return not bool(res.data)
    except Exception as exc:
        # Duplicate key violation surfaces as an exception on some client versions —
        # treat that specific failure as "already seen". Log the rest.
        msg = str(exc).lower()
        if "duplicate key" in msg or "23505" in msg or "conflict" in msg:
            return True
        logger.warning("webhook idempotency check failed | event_id=%s | err=%s", event_id, exc)
        return False


async def _send_receipt(
    db,
    user_id: str,
    inv_id: str,
    inv_data: dict,
    payment_method: str,
    transaction_id: str,
    amount_paid: float,
    receipt_id: str = None,
    notify_owner: bool = True,
    record: bool = True,
    lang: str | None = None,
) -> dict:
    """
    Send payment receipt emails (client + owner copy) and record in receipts table.

    Never raises — all errors are caught and written to receipts.send_error so
    the caller (webhook handler) always returns HTTP 200 to Stripe/PayPal.
    Returns {"client_sent": bool, "error": str | None} so a caller that has a
    person waiting (the on-demand receipt route) can report the real outcome.

    """
    import httpx as _httpx
    import uuid as _uuid

    client      = inv_data.get("client", {})
    client_email = (client.get("email") or "").strip()
    client_name  = (client.get("company") or client.get("name") or "").strip()

    # ── Fetch user settings (company name, from email, resend key, owner email)
    try:
        settings_res  = db.table("user_settings").select("data").eq("user_id", user_id).execute()
        user_settings = settings_res.data[0]["data"] if settings_res.data else {}
    except Exception:
        user_settings = {}

    resend_key, from_email, _byok = _resolve_resend_config(user_settings)
    company_name = user_settings.get("companyName", "Construction Platform")
    owner_email  = user_settings.get("ownerEmail", "") or user_settings.get("email", "")
    from_field   = f"{company_name} <{from_email}>" if company_name else from_email

    paid_at = inv_data.get("paidAt") or datetime.utcnow().isoformat()
    rc_lang  = _receipt_lang(inv_data, lang)
    reply_to = owner_email or from_email

    def _persist(row: dict) -> None:
        if not record:
            return
        try:
            db.table("receipts").upsert(row).execute()
        except Exception as exc:
            logger.exception("_send_receipt: failed to write receipts row | invoice=%s | %s", inv_id, exc)

    # ── Prepare or create the receipts row ─────────────────────────────────────
    new_id = receipt_id or str(_uuid.uuid4())
    receipt_row = {
        "id":             new_id,
        "user_id":        user_id,
        "invoice_id":     inv_id,
        "invoice_num":    str(inv_data.get("invoiceNum", "") or ""),
        "amount_paid":    round(amount_paid, 2),
        "payment_method": payment_method,
        "transaction_id": transaction_id,
        "paid_at":        paid_at,
        "client_email":   client_email,
        "client_name":    client_name,
        "receipt_sent":   False,
        "owner_notified": False,
        "send_error":     None,
    }

    if not resend_key:
        receipt_row["send_error"] = "No Resend API key configured"
        _persist(receipt_row)
        logger.warning("_send_receipt: no Resend key for user %s — receipt saved but not emailed", user_id)
        return {"client_sent": False, "error": "no_key"}

    errors = []

    # ── Send client receipt ─────────────────────────────────────────────────────
    if client_email:
        try:
            html    = _build_receipt_html(inv_data, payment_method, transaction_id, amount_paid, paid_at, company_name, owner_copy=False, lang=rc_lang)
            subject = _receipt_msg(rc_lang, "subject").format(num=inv_data.get("invoiceNum", ""), co=company_name)
            async with _httpx.AsyncClient() as hclient:
                resp = await hclient.post(
                    "https://api.resend.com/emails",
                    headers={"Authorization": f"Bearer {resend_key}", "Content-Type": "application/json"},
                    json={"from": from_field, "to": [client_email], "reply_to": reply_to, "subject": subject, "html": html},
                    timeout=10.0,
                )
            if resp.is_success:
                receipt_row["receipt_sent"] = True
                logger.info("_send_receipt: client receipt sent to %s | invoice=%s", client_email, inv_id)
            else:
                errors.append(f"client email: {resp.text[:200]}")
                logger.warning("_send_receipt: Resend client error %s | %s", resp.status_code, resp.text[:200])
        except Exception as exc:
            errors.append(f"client email: {exc}")
            logger.exception("_send_receipt: client email exception | invoice=%s", inv_id)
    else:
        logger.info("_send_receipt: no client email on invoice=%s — skipping client copy", inv_id)

    # ── Send owner copy ─────────────────────────────────────────────────────────
    if not notify_owner:
        pass
    elif owner_email:
        try:
            html_owner = _build_receipt_html(inv_data, payment_method, transaction_id, amount_paid, paid_at, company_name, owner_copy=True)
            subj_owner = f"💰 Payment received — Invoice #{inv_data.get('invoiceNum', '')} from {client_name or 'client'}"
            async with _httpx.AsyncClient() as hclient:
                resp = await hclient.post(
                    "https://api.resend.com/emails",
                    headers={"Authorization": f"Bearer {resend_key}", "Content-Type": "application/json"},
                    json={"from": from_field, "to": [owner_email], "subject": subj_owner, "html": html_owner},
                    timeout=10.0,
                )
            if resp.is_success:
                receipt_row["owner_notified"] = True
                logger.info("_send_receipt: owner copy sent to %s | invoice=%s", owner_email, inv_id)
            else:
                errors.append(f"owner email: {resp.text[:200]}")
                logger.warning("_send_receipt: Resend owner error %s | %s", resp.status_code, resp.text[:200])
        except Exception as exc:
            errors.append(f"owner email: {exc}")
            logger.exception("_send_receipt: owner email exception | invoice=%s", inv_id)
    else:
        logger.info("_send_receipt: no owner email configured for user=%s — skipping owner copy", user_id)

    if errors:
        receipt_row["send_error"] = "; ".join(errors)

    # ── Persist the receipt row ─────────────────────────────────────────────────
    _persist(receipt_row)
    return {"client_sent": bool(receipt_row["receipt_sent"]), "error": receipt_row["send_error"]}


def _stamp_processor_payment(inv_data: dict, method: str, reference: str, amount: float) -> None:
    """Record on the invoice how a processor payment arrived, so its receipt
    (in the app and on the client's link) can show method, reference and
    amount. Called by the webhooks inside the write they already do. paidAt is
    NOT touched here."""
    inv_data["payment"] = {"method": method, "reference": str(reference or "")[:80]}
    try:
        amt = round(float(amount or 0), 2)
    except (TypeError, ValueError):
        amt = 0.0
    if amt > 0:
        inv_data["amountPaid"] = amt


@app.post("/api/invoices/{inv_id}/receipt/email")
@limiter.limit(MESSAGING_LIMIT)
async def email_invoice_receipt(
    request: Request, inv_id: str, body: ReceiptEmailBody,
    user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org),
):
    """
    Email the client a receipt for a PAID invoice, on the contractor's click.

    Unlike /api/email/invoice, nothing about the invoice or the recipient comes
    from the request: the server loads the stored row, checks the caller may
    edit invoices and can read this one, and sends to the client email stored
    on it. Only a language hint is accepted.

    Sends the client copy only, and writes no receipts row (see _send_receipt).
    """
    require_safe_id(inv_id, "inv_id")
    _assert_can_write("invoices", user_id, org, "edit")
    row = _get_one_org_aware("invoices", inv_id, user_id, org["id"] if org else None)
    _require_same_company(row, org)
    inv = row.get("data") or {}
    if not isinstance(inv, dict):
        inv = {}
    if inv.get("status") != "paid":
        raise HTTPException(status_code=409, detail="This invoice is not marked paid, so it has no receipt yet")
    client = inv.get("client") if isinstance(inv.get("client"), dict) else {}
    to_email = str(client.get("email") or "").strip()
    if not to_email:
        raise HTTPException(status_code=422, detail="This invoice's client has no email address")

    pay = inv.get("payment") if isinstance(inv.get("payment"), dict) else {}
    method = str(pay.get("method") or "").strip().lower()
    if method not in _RECEIPT_METHODS:
        method = ""
    try:
        amount = float(inv.get("amountPaid") or 0)
    except (TypeError, ValueError):
        amount = 0.0
    if amount <= 0:
        from money import invoice_total as _inv_total
        amount = _inv_total(inv)

    # The business's settings and sender (_business_owner_id: the company
    # owner's for a company record): a teammate sends it as the business.
    result = await _send_receipt(
        db=get_db(), user_id=_business_owner_id(row, org) or user_id, inv_id=inv_id, inv_data=inv,
        payment_method=method, transaction_id=str(pay.get("reference") or "")[:80],
        amount_paid=amount, notify_owner=False, record=False, lang=body.lang,
    )
    if not result.get("client_sent"):
        if result.get("error") == "no_key":
            raise HTTPException(status_code=503, detail="No Resend API key — configure one in Settings → Messaging")
        logger.warning("receipt email failed | invoice=%s | user=%s | %s", inv_id, user_id, result.get("error"))
        raise HTTPException(status_code=502, detail="The receipt email could not be sent. Try again in a moment.")
    return {"sent": True, "to": to_email}


@app.post("/api/email/invoice")
@limiter.limit(MESSAGING_LIMIT)
async def send_invoice_email(body: SendInvoiceEmailBody, request: Request, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org)):
    """
    Send an invoice as a formatted HTML email via Resend.

    """
    inv_id = str((body.invoice or {}).get("id") or "")
    row, inv, to_email, public_token = _stored_doc_for_email("invoices", inv_id, user_id, org,
                                                             (body.invoice or {}).get("expect_to"))
    user_settings = _settings_of(_business_owner_id(row, org))

    resend_key, from_email, _byok = _resolve_resend_config(user_settings)
    from_name  = user_settings.get("companyName", "Construction Platform")
    from_field = f"{from_name} <{from_email}>" if from_name else from_email

    if not resend_key:
        raise HTTPException(status_code=503, detail="No Resend API key — configure one in Settings → Messaging")

    public_url = f"https://app.example.com/invoice.html?token={public_token}" if public_token else ""
    company = _company_from_settings(user_settings)
    html    = _build_invoice_html(inv, company_name=from_name, public_url=public_url)
    text    = _build_invoice_text(inv, company_name=from_name, public_url=public_url)
    subject = f"Invoice #{inv.get('invoiceNum', '')} from {from_name}"
    if inv.get("client", {}).get("company"):
        subject = f"Invoice #{inv.get('invoiceNum', '')} for {inv['client']['company']}"

    pdf_bytes = None
    try:
        pdf_bytes = _build_invoice_pdf(inv, company=company)
    except Exception as exc:
        logger.warning("invoice pdf render failed (sending without attachment) | user=%s | err=%s", user_id, exc)

    payload = {
        "from":     from_field,
        "to":       [to_email],
        "reply_to": user_settings.get("ownerEmail") or user_settings.get("email") or from_email,
        "subject":  subject,
        "html":     html,
        "text":     text,
    }
    if pdf_bytes:
        import base64 as _b64
        payload["attachments"] = [{
            "filename":    f"Invoice-{inv.get('invoiceNum', '')}.pdf",
            "content":     _b64.b64encode(pdf_bytes).decode("ascii"),
            "contentType": "application/pdf",
        }]

    import httpx as _httpx
    async with _httpx.AsyncClient() as client:
        resp = await client.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {resend_key}", "Content-Type": "application/json"},
            json=payload,
            timeout=15.0,
        )
    if not resp.is_success:
        logger.warning("invoice email failed | invoice=%s | user=%s | %s", inv_id, user_id, resp.text[:300])
        raise HTTPException(status_code=502, detail="The email could not be sent. Try again in a moment.")

    logger.info("Resend invoice sent | user=%s | to=%s | pdf=%s", user_id, to_email, bool(pdf_bytes))


    return {"sent": True, "to": to_email}


@app.post("/api/email/quote")
@limiter.limit(MESSAGING_LIMIT)
async def send_quote_email(body: SendQuoteEmailBody, request: Request, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org)):
    """
    Send a quote as a formatted HTML email via Resend, with its acceptance link.

    """
    quote_id = str((body.quote or {}).get("id") or "")
    row, quote, to_email, public_token = _stored_doc_for_email("quotes", quote_id, user_id, org,
                                                               (body.quote or {}).get("expect_to"))
    user_settings = _settings_of(_business_owner_id(row, org))

    resend_key, from_email, _byok = _resolve_resend_config(user_settings)
    company_name = user_settings.get("companyName", "Construction Platform")
    from_field   = f"{company_name} <{from_email}>" if company_name else from_email

    if not resend_key:
        raise HTTPException(status_code=503, detail="No Resend API key — configure one in Settings → Messaging")

    public_url   = f"https://app.example.com/quote.html?token={public_token}" if public_token else ""

    html    = _build_quote_html(quote, company_name=company_name, public_url=public_url)
    text    = _build_quote_text(quote, company_name=company_name, public_url=public_url)
    subject = f"Quote #{quote.get('quoteNum', '')} from {company_name}"
    if quote.get("title"):
        subject = f"Quote #{quote.get('quoteNum', '')}: {quote['title']} — {company_name}"

    import httpx as _httpx
    async with _httpx.AsyncClient() as client:
        resp = await client.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {resend_key}", "Content-Type": "application/json"},
            json={
                "from":     from_field,
                "to":       [to_email],
                "reply_to": user_settings.get("ownerEmail") or user_settings.get("email") or from_email,
                "subject":  subject,
                "html":     html,
                "text":     text,
            },
            timeout=10.0,
        )
    if not resp.is_success:
        logger.warning("quote email failed | quote=%s | user=%s | %s", quote_id, user_id, resp.text[:300])
        raise HTTPException(status_code=502, detail="The email could not be sent. Try again in a moment.")

    logger.info("Quote email sent | user=%s | to=%s | quote=%s | link=%s", user_id, to_email, quote.get("id", ""), bool(public_url))


    return {"sent": True, "to": to_email}


_PUNCH_EMAIL_COPY = {
    "en": {
        "html_lang":   "en",
        "subject":     "Punch list item",
        "subject_job": " — {job}",
        "heading":     "Punch list item assigned to you",
        "intro":       "Hi {name}, you have a new punch list item to address.",
        "priority":    "Priority",
        "due":         "Due",
        "project":     "Project",
        "greet":       "Hi {name},",
        "item":        "Punch list item: {desc}",
        "attached":    "{images} photo(s) and {files} file(s) attached.",
        "footer":      "Sent from {co} via Construction Platform.",
        "pri_low": "Low", "pri_medium": "Medium", "pri_high": "High", "pri_critical": "Critical",
    },
    "es": {
        "html_lang":   "es",
        "subject":     "Elemento de la lista de pendientes",
        "subject_job": " — {job}",
        "heading":     "Se te asignó un elemento de la lista de pendientes",
        "intro":       "Hola {name}, tienes un nuevo elemento de la lista de pendientes por atender.",
        "priority":    "Prioridad",
        "due":         "Vence",
        "project":     "Proyecto",
        "greet":       "Hola {name}:",
        "item":        "Elemento de la lista de pendientes: {desc}",
        "attached":    "{images} foto(s) y {files} archivo(s) adjuntos.",
        "footer":      "Enviado por {co} a través de Construction Platform.",
        "pri_low": "Baja", "pri_medium": "Media", "pri_high": "Alta", "pri_critical": "Crítica",
    },
}


def _punch_copy(lang: str) -> dict:
    """Copy table for the requested language, English when unrecognized."""
    return _PUNCH_EMAIL_COPY.get((lang or "").lower()[:2], _PUNCH_EMAIL_COPY["en"])


_PUNCH_SEG = __import__("re").compile(r"^[\w\-][\w.\-]{0,199}$")


def _punch_notify_path_ok(sp: str, prefix: str, job_id: str | None = None) -> bool:
    if not isinstance(sp, str) or not sp or len(sp) > 900:
        return False
    if any(c in sp for c in ("\\", "%", "?", "#", "\x00")) or sp.startswith("/") or "//" in sp:
        return False
    parts = sp.split("/")
    if len(parts) != 6 or parts[0] != prefix or parts[1] != "punch-files":
        return False
    for seg in parts[2:]:
        if seg in (".", "..") or not _PUNCH_SEG.match(seg):
            return False
    if job_id is not None and parts[2] != job_id:
        return False
    return True


@app.post("/api/punch/notify")
@limiter.limit(MESSAGING_LIMIT)
async def send_punch_notify(
    body: SendPunchNotifyBody,
    request: Request,
    user_id: str = Depends(get_current_user_id),
    org: dict | None = Depends(get_caller_org),
):
    """
    Notify an assignee about a punch-list item by email (Resend).

    Email behavior: image attachments are downloaded server-side from Supabase
    Storage, base64-encoded, and embedded as Resend inline attachments via
    `content_id`, so they render in the email body itself rather than relying
    on remote-image fetches. Non-image attachments are attached as regular files.
    Total payload is capped at 20 MB to stay under Resend's 25 MB hard limit.

    SMS is deliberately NOT sent from here. The platform does not use Twilio —
    the punch-list "text" button opens the user's own messaging app via an
    `sms:` deep link, client-side. Email keeps a server path only because that
    is what lets attached images be inlined into the message body.

    Storage paths in `attachments[]` are re-validated against the caller's
    bucket prefix server-side — only files the caller already owns can be sent.
    """
    import httpx as _httpx, base64 as _b64

    to_email = (body.to_email or "").strip()
    if not to_email:
        raise HTTPException(status_code=400, detail="to_email is required")

    _assert_can(user_id, org, "jobs", "view")
    notify_job_id = (body.job_id or "").strip() or None
    if notify_job_id is not None:
        require_safe_id(notify_job_id, "job_id")
        _get_one_org_aware("jobs", notify_job_id, user_id, org["id"] if org else None)

    item       = body.item or {}
    description = (item.get("description") or item.get("title") or "Punch list item").strip()
    due_date   = (item.get("dueDate") or "").strip()
    priority   = (item.get("priority") or "").strip()
    job_title  = (body.job_title or "").strip()
    assignee   = (body.assignee or "there").strip() or "there"
    first_name = assignee.split(" ")[0] if assignee else ""
    C          = _punch_copy(body.lang)
    pri_label  = C.get("pri_" + priority, priority)

    db = get_db()
    settings_res  = db.table("user_settings").select("data").eq("user_id", user_id).execute()
    user_settings = settings_res.data[0]["data"] if settings_res.data else {}
    company_name  = user_settings.get("companyName", "Construction Platform")

    sent_email   = False
    image_count  = 0
    file_count   = 0

    # ── Email path ───────────────────────────────────────────────────────────
    if to_email:
        resend_key, from_email, _byok = _resolve_resend_config(user_settings)
        if not resend_key:
            raise HTTPException(status_code=503, detail="No Resend API key — configure one in Settings → Messaging")
        from_field = f"{company_name} <{from_email}>" if company_name else from_email

        prefix = f"org-{org['id']}" if org else f"user-{user_id}"

        # Fetch up to 20 MB of attachments, server-side, validating ownership.
        BUDGET_BYTES = 20 * 1024 * 1024
        used_bytes   = 0
        inline_imgs  = []  # list of {file_id, name, b64, mime}
        plain_files  = []  # list of {name, b64, mime}
        skipped      = 0

        for att in (body.attachments or []):
            sp = (att.get("storage_path") or "").strip() if isinstance(att, dict) else ""
            if not _punch_notify_path_ok(sp, prefix, notify_job_id):
                if sp:
                    logger.warning("punch notify: refused attachment path | user=%s | path=%.200s", user_id, sp)
                skipped += 1
                continue
            file_name = (att.get("name") or "file")[:255]
            mime      = (att.get("mime") or "application/octet-stream").lower()
            file_id   = (att.get("file_id") or "").strip()

            try:
                blob = db.storage.from_("punch-files").download(sp)
                raw  = blob if isinstance(blob, (bytes, bytearray)) else bytes(blob)
            except Exception as exc:
                logger.warning("punch notify: skipped attachment (download failed) | path=%s | err=%s", sp, exc)
                skipped += 1
                continue

            if used_bytes + len(raw) > BUDGET_BYTES:
                logger.info("punch notify: skipped attachment (budget exceeded) | name=%s", file_name)
                skipped += 1
                continue
            used_bytes += len(raw)

            b64 = _b64.b64encode(raw).decode("ascii")
            if mime.startswith("image/") and file_id:
                inline_imgs.append({"file_id": file_id, "name": file_name, "b64": b64, "mime": mime})
                image_count += 1
            else:
                plain_files.append({"name": file_name, "b64": b64, "mime": mime})
                file_count += 1

        from html import escape as _esc
        subject = C["subject"] + (C["subject_job"].format(job=job_title) if job_title else "")
        meta_rows = ""
        if pri_label:  meta_rows += f"<tr><td style='padding:4px 0;font-size:13px;color:#6b7280'>{_esc(C["priority"])}</td><td style='padding:4px 0;font-size:13px;color:#111827;font-weight:600;text-align:right'>{_esc(pri_label)}</td></tr>"
        if due_date:   meta_rows += f"<tr><td style='padding:4px 0;font-size:13px;color:#6b7280'>{_esc(C["due"])}</td><td style='padding:4px 0;font-size:13px;color:#dc2626;font-weight:600;text-align:right'>{_esc(due_date)}</td></tr>"
        if job_title:  meta_rows += f"<tr><td style='padding:4px 0;font-size:13px;color:#6b7280'>{_esc(C["project"])}</td><td style='padding:4px 0;font-size:13px;color:#111827;font-weight:600;text-align:right'>{_esc(job_title)}</td></tr>"

        gallery_html = ""
        if inline_imgs:
            tiles = ""
            for img in inline_imgs:
                tiles += (
                    f"<td style='padding:4px;vertical-align:top'>"
                    f"<img src='cid:{_esc(img['file_id'], quote=True)}' alt='{_esc(img['name'])}' "
                    f"style='display:block;max-width:240px;width:100%;height:auto;border-radius:6px;border:1px solid #e5e7eb'/>"
                    f"<div style='font-size:11px;color:#6b7280;margin-top:4px;text-align:center;word-break:break-all'>{_esc(img['name'])}</div>"
                    f"</td>"
                )
            gallery_html = (
                f"<tr><td style='padding:18px 0 0 0'>"
                f"<div style='font-size:12px;font-weight:700;color:#6b7280;letter-spacing:.04em;text-transform:uppercase;margin-bottom:8px'>Photos</div>"
                f"<table role='presentation' cellpadding='0' cellspacing='0' border='0'><tr>{tiles}</tr></table>"
                f"</td></tr>"
            )
        files_html = ""
        if plain_files:
            files_html = (
                f"<tr><td style='padding:14px 0 0 0;font-size:12px;color:#6b7280'>"
                f"{len(plain_files)} additional file(s) attached for download."
                f"</td></tr>"
            )

        html_body = f"""<!DOCTYPE html>
<html lang="{C["html_lang"]}"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{_esc(subject)}</title></head>
<body style="margin:0;padding:24px;background:#f3f4f6;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,'Helvetica Neue',Arial,sans-serif;color:#111827">
<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" style="max-width:560px;margin:0 auto;background:#ffffff;border:1px solid #e5e7eb;border-radius:10px">
  <tr><td style="padding:24px 28px 8px 28px">
    <div style="font-size:13px;font-weight:700;color:#6b7280;letter-spacing:.04em;text-transform:uppercase;margin-bottom:6px">{_esc(company_name)}</div>
    <h1 style="margin:0 0 6px 0;font-size:20px;font-weight:700;color:#111827">{_esc(C["heading"])}</h1>
    <p style="margin:0;font-size:14px;line-height:1.55;color:#374151">{_esc(C["intro"].format(name=first_name))}</p>
  </td></tr>
  <tr><td style="padding:14px 28px 0 28px">
    <div style="padding:14px 16px;background:#f9fafb;border-radius:6px;border:1px solid #e5e7eb;font-size:14px;color:#111827;line-height:1.55">{_esc(description)}</div>
  </td></tr>
  <tr><td style="padding:6px 28px 0 28px"><table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%">{meta_rows}</table></td></tr>
  <tr><td style="padding:0 28px 0 28px"><table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%">{gallery_html}{files_html}</table></td></tr>
  <tr><td style="padding:24px 28px 28px 28px;font-size:12px;color:#6b7280">{_esc(C["footer"].format(co=company_name))}</td></tr>
</table></body></html>"""

        text_lines = [C["greet"].format(name=first_name), "", C["item"].format(desc=description)]
        if pri_label:  text_lines.append(f'{C["priority"]}: {pri_label}')
        if due_date:   text_lines.append(f'{C["due"]}: {due_date}')
        if job_title:  text_lines.append(f'{C["project"]}: {job_title}')
        if image_count or file_count:
            text_lines += ["", C["attached"].format(images=image_count, files=file_count)]
        text_lines += ["", f"— {company_name}"]
        text_body = "\n".join(text_lines)

        attachments_payload = []
        for img in inline_imgs:
            attachments_payload.append({
                "filename":    img["name"],
                "content":     img["b64"],
                "contentType": img["mime"],
                "content_id":  img["file_id"],
            })
        for f in plain_files:
            attachments_payload.append({
                "filename":    f["name"],
                "content":     f["b64"],
                "contentType": f["mime"],
            })

        payload = {
            "from":     from_field,
            "to":       [to_email],
            "reply_to": user_settings.get("ownerEmail") or user_settings.get("email") or from_email,
            "subject":  subject,
            "html":     html_body,
            "text":     text_body,
        }
        if attachments_payload:
            payload["attachments"] = attachments_payload

        async with _httpx.AsyncClient() as client:
            resp = await client.post(
                "https://api.resend.com/emails",
                headers={"Authorization": f"Bearer {resend_key}", "Content-Type": "application/json"},
                json=payload,
                timeout=20.0,
            )
        if not resp.is_success:
            raise HTTPException(status_code=502, detail=f"Resend error: {resp.text}")
        sent_email = True
        logger.info("Punch notify email sent | user=%s | to=%s | imgs=%s | files=%s | skipped=%s", user_id, to_email, image_count, file_count, skipped)

    return {"sent_email": sent_email, "images": image_count, "files": file_count}


# ── Geocoding (Mapbox Search Box API proxy) ───────────────────────────────────
# Proxies Mapbox autocomplete through the backend so the access token stays
# server-side and we can enforce per-user rate limits. Uses the session-token
# billing model: all /suggest calls sharing a session_token bill as a single
# session once /retrieve is called (~$0.75/1,000 sessions).
#
# Session token lifecycle: frontend generates a UUID on input focus, sends it
# with every /suggest, then rotates after /retrieve (or after the input blurs
# without a pick). We do not store tokens server-side — they pass through.

_MAPBOX_SUGGEST_URL  = "https://api.mapbox.com/search/searchbox/v1/suggest"
_MAPBOX_RETRIEVE_URL = "https://api.mapbox.com/search/searchbox/v1/retrieve"

@app.get("/api/geocode/autocomplete")
@limiter.limit(GENERAL_LIMIT)
async def geocode_autocomplete(
    request: Request,
    q: str = "",
    session_token: str = "",
    country: str = "us",
    user_id: str = Depends(get_current_user_id),
):
    """
    Autocomplete an address query via Mapbox Search Box /suggest.
    Returns a trimmed list of suggestions the frontend can render directly.
    The access token stays server-side; the session_token is passed through
    so Mapbox can bill suggest+retrieve as one session.
    """
    import httpx as _httpx

    q = (q or "").strip()
    if len(q) < 3:
        return {"suggestions": []}

    session_token = (session_token or "").strip()
    if not session_token or len(session_token) > 128:
        raise HTTPException(status_code=400, detail="session_token is required")

    mapbox_token = os.getenv("MAPBOX_ACCESS_TOKEN", "")
    if not mapbox_token:
        raise HTTPException(status_code=503, detail="Mapbox not configured")

    params = {
        "q": q,
        "access_token": mapbox_token,
        "session_token": session_token,
        "language": "en",
        "limit": "6",
        "types": "address,street,place,postcode",
        "country": country if country and len(country) <= 8 else "us",
    }

    try:
        async with _httpx.AsyncClient(timeout=6.0) as client:
            resp = await client.get(_MAPBOX_SUGGEST_URL, params=params)
    except _httpx.TimeoutException:
        raise HTTPException(status_code=504, detail="Mapbox timeout")
    except Exception:
        raise HTTPException(status_code=502, detail="Mapbox unreachable")

    if not resp.is_success:
        raise HTTPException(status_code=502, detail=f"Mapbox error: {resp.status_code}")

    payload = resp.json() or {}
    raw = payload.get("suggestions") or []

    suggestions = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        suggestions.append({
            "mapbox_id":       item.get("mapbox_id") or "",
            "name":            item.get("name") or "",
            "place_formatted": item.get("place_formatted") or "",
            "full_address":    item.get("full_address") or "",
            "feature_type":    item.get("feature_type") or "",
        })

    return {"suggestions": suggestions}


@app.get("/api/geocode/retrieve")
@limiter.limit(GENERAL_LIMIT)
async def geocode_retrieve(
    request: Request,
    mapbox_id: str = "",
    session_token: str = "",
    user_id: str = Depends(get_current_user_id),
):
    """
    Resolve a picked Mapbox suggestion to its full address + coordinates.
    Called once the user selects an autocomplete item. This is the billable
    end of the session (suggest calls sharing the same session_token are
    bundled into this single session).
    """
    import httpx as _httpx

    mapbox_id = (mapbox_id or "").strip()
    if not mapbox_id or len(mapbox_id) > 256:
        raise HTTPException(status_code=400, detail="mapbox_id is required")
    if not _re.match(r"^[A-Za-z0-9._~-]+$", mapbox_id):
        raise HTTPException(status_code=400, detail="Invalid mapbox_id")

    session_token = (session_token or "").strip()
    if not session_token or len(session_token) > 128:
        raise HTTPException(status_code=400, detail="session_token is required")

    mapbox_token = os.getenv("MAPBOX_ACCESS_TOKEN", "")
    if not mapbox_token:
        raise HTTPException(status_code=503, detail="Mapbox not configured")

    params = {
        "access_token":  mapbox_token,
        "session_token": session_token,
    }

    try:
        async with _httpx.AsyncClient(timeout=6.0) as client:
            resp = await client.get(f"{_MAPBOX_RETRIEVE_URL}/{mapbox_id}", params=params)
    except _httpx.TimeoutException:
        raise HTTPException(status_code=504, detail="Mapbox timeout")
    except Exception:
        raise HTTPException(status_code=502, detail="Mapbox unreachable")

    if not resp.is_success:
        raise HTTPException(status_code=502, detail=f"Mapbox error: {resp.status_code}")

    payload  = resp.json() or {}
    features = payload.get("features") or []
    if not features:
        return {"feature": None}

    f          = features[0]
    props      = f.get("properties") or {}
    geom       = f.get("geometry") or {}
    coords     = geom.get("coordinates") or []
    full_addr  = props.get("full_address") or props.get("place_formatted") or props.get("name") or ""

    return {
        "feature": {
            "full_address":    full_addr,
            "name":            props.get("name") or "",
            "place_formatted": props.get("place_formatted") or "",
            "coordinates":     {
                "lon": coords[0] if len(coords) >= 2 else None,
                "lat": coords[1] if len(coords) >= 2 else None,
            },
            "context": props.get("context") or {},
        }
    }


# ── OAuth state helpers ───────────────────────────────────────────────────────
# HMAC-signed state token used by the Stripe Connect OAuth flow (and any future
# OAuth integration) to bind the callback to the originating user without
# trusting client-side parameters.

def _oauth_state_secret() -> bytes:
    """Signing key for OAuth state tokens.

    """
    secret = (os.getenv("SUPABASE_JWT_SECRET") or os.getenv("SUPABASE_SERVICE_KEY") or "").strip()
    if not secret:
        raise HTTPException(status_code=503, detail="OAuth is not configured on this server")
    return secret.encode()


def _make_oauth_state(user_id: str) -> str:
    """Create a short-lived HMAC-signed state token for OAuth CSRF protection."""
    import hmac as _hmac, hashlib as _hashlib, time as _time
    ts  = str(int(_time.time()))
    # Full SHA-256 digest — the old [:16] truncation left only 64 bits.
    sig = _hmac.new(_oauth_state_secret(), f"{user_id}:{ts}".encode(), _hashlib.sha256).hexdigest()
    return f"{user_id}:{ts}:{sig}"


def _verify_oauth_state(state: str) -> str | None:
    """Verify HMAC state and return user_id, or None if invalid or expired (>1 h)."""
    import hmac as _hmac, hashlib as _hashlib, time as _time
    try:
        parts = (state or "").rsplit(":", 2)   # split from right → [user_id, ts, sig]
        if len(parts) != 3:
            return None
        user_id, ts, sig = parts
        if abs(int(_time.time()) - int(ts)) > 3600:
            return None
        secret   = _oauth_state_secret()
        expected = _hmac.new(secret, f"{user_id}:{ts}".encode(), _hashlib.sha256).hexdigest()
        if _hmac.compare_digest(sig, expected):
            return user_id
        # Transitional: accept the legacy 16-char truncated signature so OAuth
        # flows started before this deploy still complete. Safe to delete after
        # the 1-hour state TTL has elapsed post-deploy.
        if len(sig) == 16 and _hmac.compare_digest(sig, expected[:16]):
            return user_id
        return None
    except HTTPException:
        raise
    except Exception:
        return None


@app.post("/api/messaging/test-resend")
@limiter.limit(MESSAGING_LIMIT)
async def messaging_test_resend(request: Request, user_id: str = Depends(get_current_user_id)):
    """

    Headers (key/from never appear in body or logs):
        X-User-Resend-Key   — re_... API key from resend.com/api-keys
        X-User-Resend-From  — sender address; its domain must be verified

    The check pulls /domains from Resend (cheap, read-only) and confirms the
    From address's domain is in the verified-and-active list.
    """
    import httpx as _httpx
    key  = request.headers.get("x-user-resend-key", "").strip()
    sender = request.headers.get("x-user-resend-from", "").strip()
    if not key:
        return {"ok": False, "error": "No Resend API key supplied"}
    if not sender or "@" not in sender:
        return {"ok": False, "error": "From address is missing or malformed"}
    sender_domain = sender.rsplit("@", 1)[-1].lower()

    try:
        async with _httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                "https://api.resend.com/domains",
                headers={"Authorization": f"Bearer {key}"},
            )
    except Exception as exc:
        return {"ok": False, "error": f"Network error: {exc}"}

    if resp.status_code in (401, 403):
        return {"ok": False, "status": resp.status_code, "error": "API key rejected by Resend"}
    if not resp.is_success:
        try:
            detail = resp.json().get("message", resp.text[:200])
        except Exception:
            detail = resp.text[:200]
        return {"ok": False, "status": resp.status_code, "error": detail}

    try:
        domains = resp.json().get("data", [])
    except Exception:
        return {"ok": False, "error": "Unexpected response from Resend"}

    verified = [
        (d.get("name") or "").lower()
        for d in domains
        if (d.get("status") or "").lower() in ("verified", "active")
    ]
    if sender_domain not in verified:
        if not verified:
            return {"ok": False, "error": f"No verified domains in this Resend account — verify {sender_domain} first"}
        return {"ok": False, "error": f"{sender_domain} is not a verified domain (verified: {', '.join(verified[:3])})"}

    return {"ok": True}


from fastapi.responses import Response as _PlainResponse


# ── Public Invoice Endpoint (no auth required) ────────────────────────────────

_PUBLIC_TOKEN_RE = __import__("re").compile(r"^[0-9a-f]{64}$", __import__("re").IGNORECASE)


# What the contractor keeps to themselves on an invoice. The invoice form files
# both under "Internal notes"; the public page shows neither, so neither is
# sent to whoever holds the link. `attachments` also carries signed links to
# job photos and stored files (valid for a year).
_INVOICE_INTERNAL_FIELDS = ("internalNotes", "attachments")


def _public_invoice_view(inv):
    """The invoice as the client's link may see it: a copy without the internal fields."""
    if not isinstance(inv, dict):
        return inv
    return {k: v for k, v in inv.items() if k not in _INVOICE_INTERNAL_FIELDS}


@app.get("/api/public/invoice/{token}")
@limiter.limit("20/minute")
async def get_public_invoice(request: Request, token: str):
    """
    Return a single invoice by its public_token — no authentication required.

    This is used by the hosted public invoice page so customers can view and
    pay an invoice without logging in.

    Security:
      - Token is a 256-bit random hex string (64 chars) — not guessable.
      - No sensitive company data beyond what the contractor wants clients to see.
      - Rate-limited to 20 req/min per IP to slow token enumeration attempts.
      - Uses the service-role key (bypasses RLS) for the query — the token IS
        the secret; access is scoped to a single invoice row.

    Returns:
      {
        invoice:  { ...full invoice data object... },
        company:  { name, logo, email, phone, address, city, state, zip, website },
        paypal:   { connected: bool, email: str | null }
      }

    Returns 404 if no invoice matches the token.
    """
    # Validate token format before hitting the DB
    if not _PUBLIC_TOKEN_RE.match(token):
        raise HTTPException(status_code=404, detail="Invoice not found")

    db = get_db()

    # Fetch the invoice by public_token (service key bypasses RLS — token is the secret)
    inv_res = (
        db.table("invoices")
        .select("user_id, data")
        .eq("public_token", token)
        .execute()
    )
    if not inv_res.data:
        raise HTTPException(status_code=404, detail="Invoice not found")

    row     = inv_res.data[0]
    user_id = row["user_id"]
    inv     = row["data"]

    # Fetch company info from user_settings
    settings_res  = db.table("user_settings").select("data").eq("user_id", user_id).execute()
    user_settings = settings_res.data[0]["data"] if settings_res.data else {}

    company = {
        "name":    user_settings.get("companyName", ""),
        "logo":    user_settings.get("companyLogo", ""),
        "email":   user_settings.get("companyEmail", ""),
        "phone":   user_settings.get("companyPhone", ""),
        "address": user_settings.get("companyAddress", ""),
        "city":    user_settings.get("companyCity", ""),
        "state":   user_settings.get("companyState", ""),
        "zip":     user_settings.get("companyZip", ""),
        "website": user_settings.get("companyWebsite", ""),
    }

    # Fetch PayPal connection state
    paypal_res  = db.table("user_paypal").select("paypal_email, onboarding_complete").eq("user_id", user_id).execute()
    paypal_row  = paypal_res.data[0] if paypal_res.data else {}
    paypal_info = {
        "connected": bool(paypal_row.get("onboarding_complete")),
        "email":     paypal_row.get("paypal_email"),
    }

    # Fetch Stripe connection state (so invoice.html knows to show "Pay by Card")
    stripe_res  = db.table("user_stripe").select("onboarding_complete").eq("user_id", user_id).execute()
    stripe_row  = stripe_res.data[0] if stripe_res.data else {}
    stripe_info = {"available": bool(stripe_row.get("onboarding_complete"))}

    return {
        "invoice": _public_invoice_view(inv),
        "company": company,
        "paypal":  paypal_info,
        "stripe":  stripe_info,
    }


@app.post("/api/public/invoice/{token}/stripe-link")
@limiter.limit("10/hour")
async def public_create_stripe_link(request: Request, token: str):
    """
    Generate (or return existing) Stripe payment link for a public invoice.
    Unauthenticated — the 64-char token is the shared secret.
    Rate-limited to 10/hour per IP to prevent link-flooding.
    Returns { url: str } or raises 503 if Stripe not configured for this user.
    """
    if not _PUBLIC_TOKEN_RE.match(token):
        raise HTTPException(status_code=404, detail="Invoice not found")

    import stripe as _stripe

    db = get_db()

    inv_res = (
        db.table("invoices")
        .select("id, user_id, data")
        .eq("public_token", token)
        .execute()
    )
    if not inv_res.data:
        raise HTTPException(status_code=404, detail="Invoice not found")

    row     = inv_res.data[0]
    user_id = row["user_id"]
    inv_id  = row["id"]
    inv     = row["data"]

    # Return cached link if already generated
    if inv.get("paymentLink"):
        return {"url": inv["paymentLink"]}

    # Check Stripe connection
    stripe_res   = db.table("user_stripe").select("stripe_account_id, onboarding_complete").eq("user_id", user_id).execute()
    stripe_row   = stripe_res.data[0] if stripe_res.data else {}
    connected_id = stripe_row.get("stripe_account_id", "")
    if not stripe_row.get("onboarding_complete") or not connected_id:
        raise HTTPException(status_code=503, detail="Stripe not connected for this invoice")

    sk = _get_platform_key()
    if not sk:
        raise HTTPException(status_code=503, detail="Stripe not configured")

    settings_res  = db.table("user_settings").select("data").eq("user_id", user_id).execute()
    user_settings = settings_res.data[0]["data"] if settings_res.data else {}
    company_name  = user_settings.get("companyName", "Construction Platform")
    inv_num       = inv.get("invoiceNum", "")
    amount_cents  = _invoice_total_cents(inv)

    try:
        _stripe.api_key = sk
        price = _stripe.Price.create(
            unit_amount=amount_cents,
            currency="usd",
            product_data={
                "name": f"Invoice #{inv_num}" if inv_num else "Invoice Payment",
                "metadata": {"invoice_id": inv_id, "user_id": user_id},
            },
            stripe_account=connected_id,
        )
        link = _stripe.PaymentLink.create(
            line_items=[{"price": price.id, "quantity": 1}],
            metadata={"invoice_id": inv_id, "user_id": user_id},
            after_completion={
                "type": "hosted_confirmation",
                "hosted_confirmation": {"custom_message": f"Thank you for your payment to {company_name}."},
            },
            stripe_account=connected_id,
        )
        # Persist for future requests
        inv["paymentLink"] = link.url
        db.table("invoices").update({"data": inv}).eq("id", inv_id).eq("user_id", user_id).execute()
        logger.info("Public stripe link created | user=%s | inv=%s", user_id, inv_id)
        return {"url": link.url}

    except _stripe.error.PermissionError as exc:
        db.table("user_stripe").update({"onboarding_complete": False}).eq("user_id", user_id).execute()
        logger.warning("Public stripe link: account access revoked, cleared flag | user=%s | account=%s | %s", user_id, connected_id, exc)
        raise HTTPException(
            status_code=503,
            detail="This contractor is not currently accepting online payments. Please contact them directly.",
        )
    except _stripe.error.StripeError as exc:
        logger.error("Public stripe link failed | user=%s | %s", user_id, exc)
        raise HTTPException(status_code=502, detail=f"Stripe error: {getattr(exc, 'user_message', None) or str(exc)}")


_INVOICE_VIEW_BOT_UA_RE = _re.compile(
    r"(bot|crawler|spider|preview|scanner|slurp|fetch|facebookexternalhit|"
    r"slackbot|linkedinbot|twitterbot|whatsapp|telegram|discord|skype|"
    r"embedly|quora|pinterest|nuzzel|googleimageproxy|mediapartners)",
    _re.IGNORECASE,
)


@app.post("/api/public/invoice/{token}/view")
@limiter.limit("20/hour")
async def public_view_invoice(request: Request, token: str):
    """Record the first time a client opens the public invoice link.

    Mirrors /api/public/quote/{token}/view — idempotent, bot-filtered, fires
    a one-time "invoice opened" email to the contractor. Skips paid invoices
    (no value notifying on an already-settled invoice) and drafts.
    """
    if not _PUBLIC_TOKEN_RE.match(token):
        raise HTTPException(status_code=404, detail="Invoice not found")

    ua = (request.headers.get("user-agent") or "")[:256]
    if _INVOICE_VIEW_BOT_UA_RE.search(ua):
        logger.info("public_view_invoice: skipped bot | token=%s | ua=%s", token[:8], ua[:80])
        return {"tracked": False, "reason": "bot"}

    db = get_db()
    res = (
        db.table("invoices")
        .select("id, user_id, status, data")
        .eq("public_token", token)
        .execute()
    )
    if not res.data:
        raise HTTPException(status_code=404, detail="Invoice not found")

    row      = res.data[0]
    user_id  = row["user_id"]
    status   = row["status"]
    inv      = row["data"] or {}
    inv_id   = row["id"]

    # Log every non-bot view (independent of status / first-view gating below).
    # Service-role insert bypasses RLS; reads are scoped by RLS to invoice owner.
    import hashlib as _hashlib
    client_ip = ""
    try:
        client_ip = (request.client.host if request.client else "") or ""
    except Exception:
        client_ip = ""
    ip_hash = _hashlib.sha256(("cmp-iv|" + client_ip).encode("utf-8")).hexdigest()[:32] if client_ip else None
    try:
        db.table("invoice_views").insert({
            "invoice_id": inv_id,
            "user_id":    user_id,
            "ip_hash":    ip_hash,
            "user_agent": ua,
        }).execute()
    except Exception as exc:
        logger.warning("public_view_invoice: failed to log view | invoice=%s | %s", inv_id, exc)

    if status in ("draft", "paid", "cancelled"):
        logger.info("public_view_invoice: skipped status=%s | invoice=%s", status, inv_id)
        return {"tracked": True, "notified": False, "reason": status}

    if inv.get("firstViewedAt"):
        return {"tracked": True, "notified": False, "reason": "already_viewed"}

    from datetime import datetime as _dt, timezone as _tz
    now_iso = _dt.now(_tz.utc).isoformat()
    inv["firstViewedAt"] = now_iso
    db.table("invoices").update({"data": inv}).eq("id", inv_id).execute()
    logger.info("public_view_invoice: stamped firstViewedAt | invoice=%s | user=%s", inv_id, user_id)

    settings_res  = db.table("user_settings").select("data").eq("user_id", user_id).execute()
    user_settings = settings_res.data[0]["data"] if settings_res.data else {}

    notify_enabled = user_settings.get("notifyOnInvoiceOpened", True)
    if not notify_enabled:
        return {"tracked": True, "notified": False, "reason": "preference_off"}

    owner_email  = user_settings.get("ownerEmail", "") or user_settings.get("email", "")
    resend_key, from_email, _byok = _resolve_resend_config(user_settings)
    company_name = user_settings.get("companyName", "Construction Platform")
    from_field   = f"{company_name} <{from_email}>" if company_name else from_email

    if not owner_email:
        logger.warning("public_view_invoice: no ownerEmail configured | invoice=%s | user=%s", inv_id, user_id)
        return {"tracked": True, "notified": False, "reason": "no_owner_email"}
    if not resend_key:
        logger.warning("public_view_invoice: no RESEND_API_KEY configured | invoice=%s | user=%s", inv_id, user_id)
        return {"tracked": True, "notified": False, "reason": "no_resend_key"}

    client_name = (
        inv.get("client", {}).get("company") or
        inv.get("client", {}).get("name") or
        "Your client"
    )

    from html import escape as _esc
    import httpx as _httpx
    _cn_e            = _esc(str(client_name))
    _inum_e          = _esc(str(inv.get("invoiceNum", "")))
    _dashboard_url   = "https://app.example.com/dashboard.html#invoices"
    _unsubscribe_url = "https://app.example.com/dashboard.html#settings"
    _inum_plain      = str(inv.get("invoiceNum", ""))
    subject = f"Invoice #{_inum_plain} opened by {client_name}"
    text_notify = (
        f"{client_name} opened Invoice #{_inum_plain} for the first time.\n\n"
        f"View in dashboard: {_dashboard_url}\n\n"
        f"---\n"
        f"You are receiving this because you sent Invoice #{_inum_plain} via Construction Platform.\n"
        f"Turn off these notifications: {_unsubscribe_url}"
    )
    html_notify = f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Invoice Opened</title></head>
<body style="margin:0;padding:24px;background:#f6f8fa;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;color:#111">
<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" style="max-width:560px;margin:0 auto;background:#ffffff;border:1px solid #e5e7eb;border-radius:8px">
<tr><td style="padding:24px 28px">
<h2 style="margin:0 0 12px 0;font-size:18px;color:#111827">Invoice #{_inum_e} was opened</h2>
<p style="margin:0 0 12px 0;font-size:14px;line-height:1.5;color:#374151">{_cn_e} opened Invoice #{_inum_e} for the first time.</p>
<p style="margin:16px 0 0 0"><a href="{_dashboard_url}" style="display:inline-block;background:#1d4ed8;color:#ffffff;padding:10px 18px;border-radius:6px;text-decoration:none;font-weight:600;font-size:14px">View in dashboard</a></p>
<hr style="border:none;border-top:1px solid #e5e7eb;margin:24px 0 16px 0">
<p style="margin:0;font-size:11px;color:#6b7280">You are receiving this because you sent Invoice #{_inum_e} via Construction Platform. <a href="{_unsubscribe_url}" style="color:#6b7280">Turn off these notifications</a>.</p>
</td></tr></table>
</body>
</html>"""
    try:
        async with _httpx.AsyncClient() as hclient:
            resp = await hclient.post(
                "https://api.resend.com/emails",
                headers={"Authorization": f"Bearer {resend_key}", "Content-Type": "application/json"},
                json={
                    "from": from_field,
                    "to": [owner_email],
                    "reply_to": owner_email,
                    "subject": subject,
                    "html": html_notify,
                    "text": text_notify,
                    "headers": {
                        "List-Unsubscribe": f"<{_unsubscribe_url}>",
                        "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
                    },
                },
                timeout=10.0,
            )
        if resp.is_success:
            logger.info("public_view_invoice: notification email sent | invoice=%s | to=%s", inv_id, owner_email)
            return {"tracked": True, "notified": True}
        logger.warning("public_view_invoice: Resend rejected | invoice=%s | status=%s | body=%s", inv_id, resp.status_code, resp.text[:200])
        return {"tracked": True, "notified": False, "reason": "resend_error"}
    except Exception as exc:
        logger.warning("public_view_invoice: notification email failed | invoice=%s | err=%s", inv_id, exc)
        return {"tracked": True, "notified": False, "reason": "exception"}


# ── Cron / Scheduled Tasks (secret-keyed, no JWT) ─────────────────────────────
#
# These endpoints are designed to be hit by an external scheduler (Railway cron,
# GitHub Actions on a schedule, cron-job.org, etc.) once per day. They are
# protected by a shared secret in the X-Cron-Secret header.
#
# Required env: CRON_SECRET (any opaque string, ≥32 chars recommended).
# If unset, the endpoints return 503 so a misconfigured cron does nothing.

@app.post("/api/cron/sweep-overdue-invoices")
@limiter.limit("12/hour")
async def cron_sweep_overdue_invoices(request: Request):
    """Promote sent invoices whose due date has passed into the past-due bucket.

    Without this nightly sweep, invoices stay in 'sent' forever and the
    Past Due KPI silently under-reports. Idempotent — running it twice on
    the same day is a no-op for already-promoted rows.

    Header: X-Cron-Secret must equal env CRON_SECRET (constant-time compare).
    Returns: { scanned: int, updated: int, as_of: 'YYYY-MM-DD' }
    """
    import hmac as _hmac
    from datetime import date as _date

    expected = (os.getenv("CRON_SECRET") or "").strip()
    if not expected:
        raise HTTPException(status_code=503, detail="Cron not configured")
    provided = (request.headers.get("X-Cron-Secret") or "").strip()
    if not provided or not _hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=401, detail="Unauthorized")

    today_iso = _date.today().isoformat()
    db = get_db()

    PAGE = 1000
    offset = 0
    scanned = 0
    updated = 0

    while True:
        res = (
            db.table("invoices")
            .select("id, data")
            .eq("status", "sent")
            .range(offset, offset + PAGE - 1)
            .execute()
        )
        rows = res.data or []
        if not rows:
            break
        for row in rows:
            scanned += 1
            data = row.get("data") or {}
            due = (data.get("dueDate") or "").strip()
            if not due or due >= today_iso:
                continue
            data["status"] = "past-due"
            data["pastDueAt"] = today_iso
            try:
                db.table("invoices").update({
                    "status": "past-due",
                    "data": data,
                }).eq("id", row["id"]).execute()
                updated += 1
            except Exception as exc:
                logger.warning("sweep_overdue: update failed | invoice=%s | %s", row["id"], exc)
        if len(rows) < PAGE:
            break
        offset += PAGE

    logger.info("sweep_overdue_invoices | scanned=%d | updated=%d | as_of=%s", scanned, updated, today_iso)
    return {"scanned": scanned, "updated": updated, "as_of": today_iso}


# ── Public Quote Endpoints (no auth required) ──────────────────────────────────

@app.get("/api/public/quote/{token}")
@limiter.limit("30/minute")
async def get_public_quote(request: Request, token: str):
    """
    Return a single quote by its public_token — no authentication required.

    Security:
      - Token is a 256-bit random hex string (64 chars) — not guessable.
      - Rate-limited to 30 req/min to slow enumeration attempts.
      - Uses the service-role key (bypasses RLS) — the token IS the secret.
      - Returns 404 for draft quotes (link exists but quote not yet sent).
      - Returns 410 for expired quotes.

    Returns:
      { quote: {...}, company: {...}, expired: bool, already_accepted: bool }
    """
    if not _PUBLIC_TOKEN_RE.match(token):
        raise HTTPException(status_code=404, detail="Quote not found")

    db = get_db()
    res = (
        db.table("quotes")
        .select("id, user_id, status, data")
        .eq("public_token", token)
        .execute()
    )
    if not res.data:
        raise HTTPException(status_code=404, detail="Quote not found")

    row      = res.data[0]
    user_id  = row["user_id"]
    status   = row["status"]
    quote    = row["data"]
    quote_id = row["id"]

    # Block access to drafts — the contractor hasn't sent this yet
    if status == "draft":
        raise HTTPException(status_code=404, detail="Quote not found")

    # Check expiry — stored in quote data as expiresAt (ISO date string)
    from datetime import datetime as _dt, timezone as _tz
    expires_at = quote.get("expiresAt", "")
    is_expired = False
    if expires_at:
        try:
            exp = _dt.fromisoformat(expires_at[:10]).replace(tzinfo=_tz.utc)
            # Use end-of-day for the expiry date
            is_expired = _dt.now(_tz.utc) > exp.replace(hour=23, minute=59, second=59)
        except Exception:
            pass

    # Fetch company info from user_settings
    settings_res  = db.table("user_settings").select("data").eq("user_id", user_id).execute()
    user_settings = settings_res.data[0]["data"] if settings_res.data else {}

    company = {
        "name":    user_settings.get("companyName", ""),
        "logo":    user_settings.get("companyLogo", ""),
        "email":   user_settings.get("companyEmail", ""),
        "phone":   user_settings.get("companyPhone", ""),
        "address": user_settings.get("companyAddress", ""),
        "city":    user_settings.get("companyCity", ""),
        "state":   user_settings.get("companyState", ""),
        "zip":     user_settings.get("companyZip", ""),
        "website": user_settings.get("companyWebsite", ""),
    }

    already_accepted         = status == "approved"
    already_changes_requested = status == "changes-requested"

    return {
        "quote":                    quote,
        "company":                  company,
        "expired":                  is_expired,
        "already_accepted":         already_accepted,
        "already_changes_requested": already_changes_requested,
        "status":                   status,
    }


_QUOTE_VIEW_BOT_UA_RE = _re.compile(
    r"(bot|crawler|spider|preview|scanner|slurp|fetch|facebookexternalhit|"
    r"slackbot|linkedinbot|twitterbot|whatsapp|telegram|discord|skype|"
    r"embedly|quora|pinterest|nuzzel|googleimageproxy|mediapartners)",
    _re.IGNORECASE,
)


@app.post("/api/public/quote/{token}/view")
@limiter.limit("20/hour")
async def public_view_quote(request: Request, token: str):
    """
    Record the first time a client opens the public quote link.
    - Idempotent: only fires the notification email on the very first view.
    - Stores firstViewedAt in quote data JSONB.
    - Sends one-time "quote opened" email to the contractor, unless the
      contractor has disabled the preference.
    - Link-preview bots (Gmail / Outlook / Slack / etc.) are detected by
      User-Agent and skipped entirely so they do not stamp firstViewedAt.
    """
    if not _PUBLIC_TOKEN_RE.match(token):
        raise HTTPException(status_code=404, detail="Quote not found")

    # Skip obvious link-preview bots before touching the DB — do NOT stamp
    # firstViewedAt for them, or the real client open becomes a silent no-op.
    ua = (request.headers.get("user-agent") or "")[:256]
    if _QUOTE_VIEW_BOT_UA_RE.search(ua):
        logger.info("public_view_quote: skipped bot | token=%s | ua=%s", token[:8], ua[:80])
        return {"tracked": False, "reason": "bot"}

    db = get_db()
    res = (
        db.table("quotes")
        .select("id, user_id, status, data")
        .eq("public_token", token)
        .execute()
    )
    if not res.data:
        raise HTTPException(status_code=404, detail="Quote not found")

    row      = res.data[0]
    user_id  = row["user_id"]
    status   = row["status"]
    quote    = row["data"]
    quote_id = row["id"]

    if status == "draft":
        logger.info("public_view_quote: skipped draft | quote=%s", quote_id)
        return {"tracked": False, "reason": "draft"}

    # Idempotent — only track and notify on first view
    if quote.get("firstViewedAt"):
        logger.info("public_view_quote: skipped already-viewed | quote=%s", quote_id)
        return {"tracked": False, "reason": "already_viewed"}

    from datetime import datetime as _dt, timezone as _tz
    now_iso = _dt.now(_tz.utc).isoformat()
    quote["firstViewedAt"] = now_iso

    db.table("quotes").update({"data": quote}).eq("id", quote_id).execute()
    logger.info("public_view_quote: stamped firstViewedAt | quote=%s | user=%s", quote_id, user_id)

    # Notify contractor — fire-and-forget, swallow all errors
    settings_res  = db.table("user_settings").select("data").eq("user_id", user_id).execute()
    user_settings = settings_res.data[0]["data"] if settings_res.data else {}

    # Respect contractor preference (default: enabled). Stamping still happens
    # so the dashboard can show the "Opened" badge even when email is off.
    notify_enabled = user_settings.get("notifyOnQuoteOpened", True)
    if not notify_enabled:
        logger.info("public_view_quote: email disabled by user preference | quote=%s", quote_id)
        return {"tracked": True, "notified": False, "reason": "preference_off"}

    owner_email   = user_settings.get("ownerEmail", "") or user_settings.get("email", "")
    resend_key, from_email, _byok = _resolve_resend_config(user_settings)
    company_name  = user_settings.get("companyName", "Construction Platform")
    from_field    = f"{company_name} <{from_email}>" if company_name else from_email

    if not owner_email:
        logger.warning("public_view_quote: no ownerEmail in settings — cannot notify | quote=%s | user=%s", quote_id, user_id)
        return {"tracked": True, "notified": False, "reason": "no_owner_email"}
    if not resend_key:
        logger.warning("public_view_quote: no RESEND_API_KEY configured — cannot notify | quote=%s | user=%s", quote_id, user_id)
        return {"tracked": True, "notified": False, "reason": "no_resend_key"}

    client_name = (
        quote.get("client", {}).get("company") or
        quote.get("client", {}).get("name") or
        "Your client"
    )

    from html import escape as _esc
    import httpx as _httpx
    _cn_e    = _esc(str(client_name))
    _qnum_e  = _esc(str(quote.get("quoteNum", "")))
    _title_e = _esc(str(quote.get("title", "")))
    _dashboard_url = "https://app.example.com/dashboard.html#quotes"
    _unsubscribe_url = "https://app.example.com/dashboard.html#settings"
    _qnum_plain  = str(quote.get("quoteNum", ""))
    _title_plain = str(quote.get("title", ""))
    _title_suffix_plain = f" — {_title_plain}" if _title_plain else ""
    _title_suffix_html  = f" \u2014 {_title_e}" if _title_e else ""
    subject  = f"Quote #{_qnum_plain} opened by {client_name}"
    text_notify = (
        f"{client_name} opened Quote #{_qnum_plain}{_title_suffix_plain} for the first time.\n\n"
        f"View in dashboard: {_dashboard_url}\n\n"
        f"---\n"
        f"You are receiving this because you sent Quote #{_qnum_plain} via Construction Platform.\n"
        f"Turn off these notifications: {_unsubscribe_url}"
    )
    html_notify = f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Quote Opened</title></head>
<body style="margin:0;padding:24px;background:#f6f8fa;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;color:#111">
<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" style="max-width:560px;margin:0 auto;background:#ffffff;border:1px solid #e5e7eb;border-radius:8px">
<tr><td style="padding:24px 28px">
<h2 style="margin:0 0 12px 0;font-size:18px;color:#111827">Quote #{_qnum_e} was opened</h2>
<p style="margin:0 0 12px 0;font-size:14px;line-height:1.5;color:#374151">{_cn_e} opened Quote #{_qnum_e}{_title_suffix_html} for the first time.</p>
<p style="margin:16px 0 0 0"><a href="{_dashboard_url}" style="display:inline-block;background:#1d4ed8;color:#ffffff;padding:10px 18px;border-radius:6px;text-decoration:none;font-weight:600;font-size:14px">View in dashboard</a></p>
<hr style="border:none;border-top:1px solid #e5e7eb;margin:24px 0 16px 0">
<p style="margin:0;font-size:11px;color:#6b7280">You are receiving this because you sent Quote #{_qnum_e} via Construction Platform. <a href="{_unsubscribe_url}" style="color:#6b7280">Turn off these notifications</a>.</p>
</td></tr></table>
</body>
</html>"""
    try:
        async with _httpx.AsyncClient() as hclient:
            resp = await hclient.post(
                "https://api.resend.com/emails",
                headers={"Authorization": f"Bearer {resend_key}", "Content-Type": "application/json"},
                json={
                    "from": from_field,
                    "to": [owner_email],
                    "reply_to": owner_email,
                    "subject": subject,
                    "html": html_notify,
                    "text": text_notify,
                    "headers": {
                        "List-Unsubscribe": f"<{_unsubscribe_url}>",
                        "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
                    },
                },
                timeout=10.0,
            )
        if resp.is_success:
            logger.info("public_view_quote: notification email sent | quote=%s | to=%s", quote_id, owner_email)
            return {"tracked": True, "notified": True}
        logger.warning("public_view_quote: Resend rejected email | quote=%s | status=%s | body=%s", quote_id, resp.status_code, resp.text[:200])
        return {"tracked": True, "notified": False, "reason": "resend_error"}
    except Exception as exc:
        logger.warning("public_view_quote: notification email failed | quote=%s | err=%s", quote_id, exc)
        return {"tracked": True, "notified": False, "reason": "exception"}


@app.post("/api/public/quote/{token}/accept")
@limiter.limit("5/hour")
async def public_accept_quote(request: Request, token: str, body: QuoteAcceptBody):
    """
    Customer accepts the quote by typing their name.
    - Validates token, checks not already accepted and not expired.
    - Updates quote status to 'approved'.
    - Stores acceptance metadata (name, IP, timestamp) in quote data.
    - Sends email notification to the contractor.
    Rate-limited to 5/hour per IP — one acceptance per quote is the expected flow.
    """
    if not _PUBLIC_TOKEN_RE.match(token):
        raise HTTPException(status_code=404, detail="Quote not found")

    db = get_db()
    res = (
        db.table("quotes")
        .select("id, user_id, status, data")
        .eq("public_token", token)
        .execute()
    )
    if not res.data:
        raise HTTPException(status_code=404, detail="Quote not found")

    row      = res.data[0]
    user_id  = row["user_id"]
    status   = row["status"]
    quote    = row["data"]
    quote_id = row["id"]

    if status == "draft":
        raise HTTPException(status_code=404, detail="Quote not found")
    if status == "approved":
        raise HTTPException(status_code=409, detail="This quote has already been accepted")
    if status == "converted":
        raise HTTPException(status_code=409, detail="This quote has already been converted to a job")

    # Check expiry
    from datetime import datetime as _dt, timezone as _tz
    expires_at = quote.get("expiresAt", "")
    if expires_at:
        try:
            exp = _dt.fromisoformat(expires_at[:10]).replace(tzinfo=_tz.utc)
            if _dt.now(_tz.utc) > exp.replace(hour=23, minute=59, second=59):
                raise HTTPException(status_code=410, detail="This quote has expired")
        except HTTPException:
            raise
        except Exception:
            pass

    # Capture client IP for audit trail
    client_ip = (
        request.headers.get("x-forwarded-for", "").split(",")[0].strip()
        or request.headers.get("x-real-ip", "")
        or str(request.client.host if request.client else "unknown")
    )
    now_iso = _dt.now(_tz.utc).isoformat()

    # Store acceptance metadata in the quote data object
    quote["status"]         = "approved"
    quote["approvedAt"]     = now_iso
    quote["acceptedBy"]     = body.name
    quote["acceptedAt"]     = now_iso
    quote["acceptedIp"]     = client_ip
    if body.signature_image:
        quote["signatureImage"] = body.signature_image

    db.table("quotes").update({
        "status": "approved",
        "data":   quote,
    }).eq("id", quote_id).execute()

    # Send email notification to the contractor
    settings_res  = db.table("user_settings").select("data").eq("user_id", user_id).execute()
    user_settings = settings_res.data[0]["data"] if settings_res.data else {}
    owner_email   = user_settings.get("ownerEmail", "") or user_settings.get("email", "")
    resend_key, from_email, _byok = _resolve_resend_config(user_settings)
    company_name  = user_settings.get("companyName", "Construction Platform")
    from_field    = f"{company_name} <{from_email}>" if company_name else from_email

    client_name = (
        quote.get("client", {}).get("company") or
        quote.get("client", {}).get("name") or
        body.name
    )

    if owner_email and resend_key:
        from html import escape as _esc
        import httpx as _httpx
        _name_e    = _esc(body.name)
        _client_e  = _esc(str(client_name))
        _qnum_e    = _esc(str(quote.get('quoteNum', '')))
        _title_e   = _esc(str(quote.get('title', '')))
        _ip_e      = _esc(str(client_ip))
        subject     = f"✅ Quote #{quote.get('quoteNum', '')} accepted by {body.name}"
        html_notify = f"""<!DOCTYPE html><html><body style="font-family:sans-serif;padding:32px;color:#111">
<h2 style="color:#16a34a">Quote Accepted</h2>
<p><strong>{_name_e}</strong> has accepted Quote #{_qnum_e}
{(' — ' + _title_e) if _title_e else ''}.</p>
<table style="border-collapse:collapse;margin:16px 0">
  <tr><td style="padding:6px 16px 6px 0;color:#6b7280;font-size:13px">Client</td>
      <td style="padding:6px 0;font-size:13px;font-weight:600">{_client_e}</td></tr>
  <tr><td style="padding:6px 16px 6px 0;color:#6b7280;font-size:13px">Accepted by</td>
      <td style="padding:6px 0;font-size:13px">{_name_e}</td></tr>
  <tr><td style="padding:6px 16px 6px 0;color:#6b7280;font-size:13px">Accepted at</td>
      <td style="padding:6px 0;font-size:13px">{_esc(now_iso)}</td></tr>
  <tr><td style="padding:6px 16px 6px 0;color:#6b7280;font-size:13px">IP address</td>
      <td style="padding:6px 0;font-size:13px">{_ip_e}</td></tr>
</table>
<p style="color:#6b7280;font-size:13px">Log in to Construction Platform to convert this quote to a job or invoice.</p>
</body></html>"""
        try:
            async with _httpx.AsyncClient() as hclient:
                await hclient.post(
                    "https://api.resend.com/emails",
                    headers={"Authorization": f"Bearer {resend_key}", "Content-Type": "application/json"},
                    json={"from": from_field, "to": [owner_email], "subject": subject, "html": html_notify},
                    timeout=10.0,
                )
        except Exception as exc:
            logger.warning("public_accept_quote: notification email failed | %s", exc)

    logger.info("Quote accepted publicly | quote=%s | by=%s | ip=%s", quote_id, body.name, client_ip)
    return {"accepted": True, "name": body.name}


@app.post("/api/public/quote/{token}/request-changes")
@limiter.limit("10/hour")
async def public_request_quote_changes(request: Request, token: str, body: QuoteRequestChangesBody):
    """
    Customer requests changes to the quote.
    - Updates quote status to 'changes-requested'.
    - Stores the customer's name and note in quote data.
    - Sends email notification to the contractor with the customer's note.
    """
    if not _PUBLIC_TOKEN_RE.match(token):
        raise HTTPException(status_code=404, detail="Quote not found")

    db = get_db()
    res = (
        db.table("quotes")
        .select("id, user_id, status, data")
        .eq("public_token", token)
        .execute()
    )
    if not res.data:
        raise HTTPException(status_code=404, detail="Quote not found")

    row      = res.data[0]
    user_id  = row["user_id"]
    status   = row["status"]
    quote    = row["data"]
    quote_id = row["id"]

    if status == "draft":
        raise HTTPException(status_code=404, detail="Quote not found")
    if status == "approved":
        raise HTTPException(status_code=409, detail="This quote has already been accepted")
    if status == "converted":
        raise HTTPException(status_code=409, detail="This quote has already been converted")

    from datetime import datetime as _dt, timezone as _tz
    now_iso   = _dt.now(_tz.utc).isoformat()
    client_ip = (
        request.headers.get("x-forwarded-for", "").split(",")[0].strip()
        or request.headers.get("x-real-ip", "")
        or str(request.client.host if request.client else "unknown")
    )

    # Store change request metadata in quote data
    quote["status"]            = "changes-requested"
    quote["changesRequestedAt"] = now_iso
    quote["changesRequestedBy"] = body.name
    quote["changesRequestedNote"] = (body.note or "").strip()

    db.table("quotes").update({
        "status": "changes-requested",
        "data":   quote,
    }).eq("id", quote_id).execute()

    # Notify the contractor
    settings_res  = db.table("user_settings").select("data").eq("user_id", user_id).execute()
    user_settings = settings_res.data[0]["data"] if settings_res.data else {}
    owner_email   = user_settings.get("ownerEmail", "") or user_settings.get("email", "")
    resend_key, from_email, _byok = _resolve_resend_config(user_settings)
    company_name  = user_settings.get("companyName", "Construction Platform")
    from_field    = f"{company_name} <{from_email}>" if company_name else from_email

    client_name = (
        quote.get("client", {}).get("company") or
        quote.get("client", {}).get("name") or
        body.name
    )
    import html as _html_mod
    _note_e   = _html_mod.escape(str(body.note or "").strip())
    note_html = f"<blockquote style='border-left:3px solid #e5e7eb;margin:12px 0;padding:8px 16px;color:#374151'>{_note_e}</blockquote>" if _note_e else "<p style='color:#6b7280;font-size:13px'>(No specific note provided)</p>"

    if owner_email and resend_key:
        import httpx as _httpx
        _name_e2   = _html_mod.escape(body.name)
        _client_e2 = _html_mod.escape(str(client_name))
        _qnum_e2   = _html_mod.escape(str(quote.get('quoteNum', '')))
        _title_e2  = _html_mod.escape(str(quote.get('title', '')))
        subject     = f"⚠️ Quote #{quote.get('quoteNum', '')} — changes requested by {body.name}"
        html_notify = f"""<!DOCTYPE html><html><body style="font-family:sans-serif;padding:32px;color:#111">
<h2 style="color:#d97706">Changes Requested</h2>
<p><strong>{_name_e2}</strong> has reviewed Quote #{_qnum_e2}
{(' — ' + _title_e2) if _title_e2 else ''} and is requesting changes.</p>
<table style="border-collapse:collapse;margin:16px 0">
  <tr><td style="padding:6px 16px 6px 0;color:#6b7280;font-size:13px">Client</td>
      <td style="padding:6px 0;font-size:13px;font-weight:600">{_client_e2}</td></tr>
  <tr><td style="padding:6px 16px 6px 0;color:#6b7280;font-size:13px">Requested by</td>
      <td style="padding:6px 0;font-size:13px">{_name_e2}</td></tr>
  <tr><td style="padding:6px 16px 6px 0;color:#6b7280;font-size:13px">Time</td>
      <td style="padding:6px 0;font-size:13px">{_html_mod.escape(now_iso)}</td></tr>
</table>
<div style="margin:16px 0">
  <div style="font-size:13px;font-weight:600;color:#6b7280;margin-bottom:8px">CUSTOMER NOTE</div>
  {note_html}
</div>
<p style="color:#6b7280;font-size:13px">Log in to Construction Platform to edit and re-send the quote.</p>
</body></html>"""
        try:
            async with _httpx.AsyncClient() as hclient:
                await hclient.post(
                    "https://api.resend.com/emails",
                    headers={"Authorization": f"Bearer {resend_key}", "Content-Type": "application/json"},
                    json={"from": from_field, "to": [owner_email], "subject": subject, "html": html_notify},
                    timeout=10.0,
                )
        except Exception as exc:
            logger.warning("public_request_quote_changes: notification email failed | %s", exc)

    logger.info("Quote changes requested publicly | quote=%s | by=%s", quote_id, body.name)
    return {"requested": True, "name": body.name}


# ── Stripe ─────────────────────────────────────────────────────────────────────
#
# Security model:
#   - All authenticated endpoints require a valid Supabase JWT.
#   - The Stripe secret key is NEVER accepted from the request body.
#   - Connected account ID is stored in the dedicated user_stripe table.
#   - The OAuth callback (GET /api/stripe/connect/callback) is unauthenticated
#     because Stripe cannot send JWTs, but the user_id is carried in the
#     OAuth state parameter and only account_id returned by Stripe is trusted.
#   - The webhook endpoint is unauthenticated (Stripe cannot send JWTs)
#     but is secured via Stripe's HMAC-SHA256 signature verification.
#   - The payment amount is calculated server-side from the invoice stored
#     in Supabase — the client cannot manipulate prices.


def _get_platform_key() -> str:
    """."""
    return str(os.getenv("STRIPE_PLATFORM_SECRET_KEY") or "")


def _invoice_total_cents(inv: dict) -> int:
    """
    Calculate the invoice total in cents (Stripe unit) from the stored invoice dict.

    This is the amount actually charged to the customer's card, so it is the last
    line of defence on the optional-line rule: an optional line is an add-on the
    customer has not accepted and must never be charged. Every conversion path into
    an invoice already filters optional lines out, which should make the filter here
    unreachable — it is deliberately duplicated so the guarantee is structural rather
    than dependent on each conversion path staying correct.


    It used to carry its own copy of the formula. There were six such copies in
    this file; a second copy of a money rule is the recurring defect in this
    codebase, so the copies now delegate instead.
    """
    from money import invoice_total          # local: keeps main's import graph flat

    total = invoice_total(inv)               # already clamped at 0 and rounded to cents
    return max(50, int(round(total * 100)))  # Stripe minimum charge is $0.50


def _stripe_html_page(success: bool, redirect_url: str) -> HTMLResponse:
    """
    Return a self-contained HTML page shown in the OAuth tab after Stripe completes.
    Avoids the FRONTEND_URL misconfiguration that caused 'Not Found' redirects.
    If the tab was opened as a popup (window.opener exists), redirects the parent
    tab and closes this one.  Otherwise auto-redirects after 2.5 s.
    """
    import json as _json
    from html import escape as _esc
    url_safe = _esc(redirect_url, quote=True)
    url_json = _json.dumps(redirect_url)   # safe JS string literal

    if success:
        icon, title, msg, btn_color = (
            "&#x2705;", "Stripe Connected!",
            "Your Stripe account is now linked to Construction Platform. "
            "You can close this tab or return to your dashboard.",
            "#0073ea",
        )
        js_extra = "else{setTimeout(function(){window.location.href=u},2500)}"
    else:
        icon, title, msg, btn_color = (
            "&#x274C;", "Connection Failed",
            "There was a problem connecting your Stripe account. "
            "Please return to your dashboard and try again.",
            "#6b7280",
        )
        js_extra = ""

    # Escape < and > so the URL can never break out of the script context
    # (Python's json.dumps does not escape these by default)
    url_json_safe = url_json.replace("<", "\\u003c").replace(">", "\\u003e")

    parts = [
        '<!DOCTYPE html><html lang="en"><head>',
        '<meta charset="UTF-8">',
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        '<title>', title, ' \u2014 Construction Platform</title>',
        '<style>',
        '*{box-sizing:border-box;margin:0;padding:0}',
        'body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;',
        'display:flex;align-items:center;justify-content:center;min-height:100vh;background:#f3f4f6}',
        '.card{background:#fff;border-radius:12px;padding:48px 36px;text-align:center;',
        'max-width:400px;width:100%;box-shadow:0 4px 24px rgba(0,0,0,.08)}',
        '.icon{font-size:52px;margin-bottom:16px}',
        'h1{font-size:22px;font-weight:700;color:#111827;margin-bottom:8px}',
        'p{font-size:15px;color:#6b7280;margin-bottom:24px;line-height:1.5}',
        '.btn{display:inline-block;background:', btn_color, ';color:#fff;',
        'padding:12px 28px;border-radius:8px;text-decoration:none;font-size:15px;font-weight:600}',
        '</style></head><body>',
        '<div class="card">',
        '<div class="icon">', icon, '</div>',
        '<h1>', title, '</h1>',
        '<p>', msg, '</p>',
        '<a class="btn" href="', url_safe, '">Return to Dashboard</a>',
        '</div>',
        '<script>',
        'var u=', url_json_safe, ';',
        'if(window.opener&&!window.opener.closed){',
        'try{window.opener.location.href=u;setTimeout(function(){window.close()},400)}',
        'catch(e){window.location.href=u}',
        '}', js_extra,
        '</script>',
        '</body></html>',
    ]
    return HTMLResponse(content=''.join(parts))


@app.post("/api/stripe/connect/onboard")
@limiter.limit(GENERAL_LIMIT)
async def stripe_connect_onboard(body: OnboardStripeBody, request: Request, user_id: str = Depends(get_current_user_id)):
    """
    Build a Stripe Connect OAuth URL and return it as {onboarding_url}.
    The frontend opens this URL in a new tab; Stripe redirects to /callback when done.
    """
    try:
        from urllib.parse import urlencode

        client_id = os.getenv("STRIPE_PLATFORM_CLIENT_ID", "").strip()
        if not client_id:
            raise HTTPException(
                status_code=503,
                detail="Stripe Connect is not configured — set STRIPE_PLATFORM_CLIENT_ID in Railway environment variables.",
            )

        api_base  = os.getenv("API_BASE_URL", "https://api.example.com").rstrip("/")
        callback  = f"{api_base}/api/stripe/connect/callback"

        params: dict = {
            "response_type": "code",
            "client_id":     client_id,
            "scope":         "read_write",
            "redirect_uri":  callback,
            # HMAC-signed state — prevents account-takeover via forged OAuth callbacks.
            "state":         _make_oauth_state(user_id),
        }
        if body.email:
            params["stripe_user[email]"] = body.email

        oauth_url = "https://connect.stripe.com/oauth/authorize?" + urlencode(params)
        logger.info("Stripe onboard URL built | user=%s | client_id=%s...", user_id, client_id[:8])
        return {"onboarding_url": oauth_url}

    except HTTPException:
        raise
    except Exception as exc:
        logger.error("stripe_connect_onboard unexpected error | user=%s | %s: %s", user_id, type(exc).__name__, exc)
        raise HTTPException(status_code=500, detail=f"Internal error building Stripe onboarding URL: {type(exc).__name__}")


@app.get("/api/stripe/connect/callback")
async def stripe_connect_callback(
    request: Request,
    code: str = None,
    state: str = None,
    error: str = None,
    error_description: str = None,
):
    """
    OAuth callback — Stripe redirects here after the user completes onboarding.
    Exchanges the one-time code for a stripe_user_id, saves to user_stripe,
    then returns a self-contained HTML page that redirects the tab back to the
    dashboard (or closes itself if opened as a popup).
    This endpoint is intentionally unauthenticated (Stripe cannot send JWTs);
    the user_id is carried in the state parameter.
    """
    import stripe as _stripe

    base_url = os.getenv("FRONTEND_URL", "https://app.example.com").rstrip("/")
    success_url = f"{base_url}/dashboard.html?stripe=connected"
    error_url   = f"{base_url}/dashboard.html?stripe=error"

    if error or not code or not state:
        logger.warning("Stripe OAuth error | error=%s | desc=%s", error, error_description)
        return _stripe_html_page(success=False, redirect_url=error_url)

    # Verify HMAC-signed state — rejects forged callbacks that carry a victim's user_id.
    user_id = _verify_oauth_state(state)
    if not user_id:
        logger.warning("Stripe OAuth: invalid or expired state token")
        return _stripe_html_page(success=False, redirect_url=error_url)

    sk = _get_platform_key()
    if not sk:
        logger.error("Stripe OAuth callback: STRIPE_PLATFORM_SECRET_KEY not set")
        return _stripe_html_page(success=False, redirect_url=error_url)

    try:
        _stripe.api_key = sk
        token_response   = _stripe.OAuth.token(grant_type="authorization_code", code=code)
        stripe_account_id = token_response.get("stripe_user_id", "")
        if not stripe_account_id:
            raise ValueError("No stripe_user_id in OAuth response")

        # Fetch account to capture email
        account     = _stripe.Account.retrieve(stripe_account_id)
        stripe_email = account.get("email") or ""

        db = get_db()
        db.table("user_stripe").upsert({
            "user_id":             user_id,
            "stripe_account_id":   stripe_account_id,
            "stripe_email":        stripe_email,
            "onboarding_complete": True,
        }).execute()

        logger.info("Stripe connected | user=%s | account=%s", user_id, stripe_account_id)
        return _stripe_html_page(success=True, redirect_url=success_url)

    except _stripe.error.StripeError as exc:
        logger.error("Stripe OAuth token exchange failed: %s", exc)
        return _stripe_html_page(success=False, redirect_url=error_url)
    except Exception as exc:
        logger.error("Stripe OAuth callback unexpected error: %s", exc)
        return _stripe_html_page(success=False, redirect_url=error_url)


@app.get("/api/stripe/connect/status")
@limiter.limit(GENERAL_LIMIT)
async def stripe_connect_status(request: Request, user_id: str = Depends(get_current_user_id)):
    """
    Return the Stripe connection status for the authenticated user.

    Reads from the user_stripe table (not user_settings).

    Returns:
      { connected: true,  email: str, account_id: str }
      { connected: false, email: null, account_id: null, reason: str }

    Never raises — returns connected:false on any error so the UI
    degrades gracefully when the table is missing or Supabase is unreachable.
    """
    _not_connected = {"connected": False, "email": None, "account_id": None}
    try:
        db  = get_db()
        res = db.table("user_stripe").select("stripe_account_id, stripe_email, onboarding_complete").eq("user_id", user_id).execute()

        if not res.data:
            return {**_not_connected, "reason": "not_connected"}

        row = res.data[0]
        if not row.get("onboarding_complete"):
            return {**_not_connected, "reason": "details_incomplete"}

        return {
            "connected":  True,
            "email":      row.get("stripe_email") or "",
            "account_id": row.get("stripe_account_id") or "",
        }
    except Exception as exc:
        logger.error("stripe_connect_status error | user=%s | %s", user_id, exc)
        return {**_not_connected, "reason": "server_error"}


@app.delete("/api/stripe/connect/disconnect")
@limiter.limit("10/hour")
async def stripe_connect_disconnect(request: Request, user_id: str = Depends(get_current_user_id)):
    """
    Remove the user's Stripe connection from user_stripe.
    Does NOT delete the Stripe account — the contractor keeps their Stripe account.
    Existing payment links on invoices will remain but new ones cannot be created.
    """
    db = get_db()
    db.table("user_stripe").delete().eq("user_id", user_id).execute()
    return {"disconnected": True}


@app.post("/api/stripe/platform-webhook")
@limiter.limit("60/minute")
async def stripe_platform_webhook(request: Request):
    """
    Receive Stripe Connect platform webhook events for all connected accounts.

    Register ONE endpoint in:
      Stripe Dashboard → Connect → Webhooks → Add endpoint
      URL: https://api.example.com/api/stripe/platform-webhook
      Event: checkout.session.completed

    Set STRIPE_PLATFORM_WEBHOOK_SECRET in Railway env vars with the signing secret.

    On checkout.session.completed the invoice identified by metadata.invoice_id
    (written when the payment link was created) is marked as paid in Supabase.
    """
    import stripe as _stripe
    import json as _json

    payload = await request.body()
    sig     = request.headers.get("stripe-signature", "")

    webhook_secret = os.getenv("STRIPE_PLATFORM_WEBHOOK_SECRET", "")

    # Refuse to process unsigned payloads — accepting unsigned events would allow anyone
    # to POST a fake checkout.session.completed and mark invoices as paid without payment.
    # (The per-user webhook at /api/stripe/webhook/{user_id} has the same guard.)
    if not webhook_secret:
        logger.error("stripe_platform_webhook: STRIPE_PLATFORM_WEBHOOK_SECRET not configured — rejecting request")
        raise HTTPException(status_code=503, detail="Webhook secret not configured")

    try:
        event = _stripe.Webhook.construct_event(payload, sig, webhook_secret)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid webhook signature")

    db = get_db()

    # Idempotency guard — a retried checkout.session.completed would otherwise
    # re-email the receipt and re-stamp invoice.paidAt.
    if _webhook_event_seen(db, event.get("id", ""), "stripe_platform"):
        return {"received": True, "duplicate": True}

    if event.get("type") == "checkout.session.completed":
        session  = event["data"]["object"]
        metadata = session.get("metadata") or {}
        inv_id   = metadata.get("invoice_id", "")
        user_id  = metadata.get("user_id", "")

        import re as _re
        # The two ids have DIFFERENT shapes and must be validated differently:
        #   invoices.id      TEXT  — 'inv' + Date.now() + rand  (schema.sql:71)
        #   invoices.user_id UUID                                (schema.sql:72)
        # Validating both as UUIDs rejected every real payment for ~170 days.
        _uuid_re = _re.compile(
            r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
            _re.IGNORECASE,
        )
        _safe_id_re = _re.compile(r"^[a-zA-Z0-9_\-]{1,128}$")
        inv_ok  = bool(inv_id) and bool(_safe_id_re.match(inv_id))
        user_ok = bool(user_id) and bool(_uuid_re.match(user_id))
        if not inv_ok or not user_ok:
            # Log instead of returning a silent 200. This branch swallowed every
            # Stripe payment for ~170 days precisely because a rejection was
            # indistinguishable from success. Never log the raw metadata payload.
            logger.warning(
                "stripe_platform webhook: rejected checkout.session.completed | "
                "event=%s invoice_id_ok=%s user_id_ok=%s invoice_id_len=%d",
                event.get("id", ""), inv_ok, user_ok, len(inv_id or ""),
            )
            return {"received": True}
        inv_res = (
            db.table("invoices")
            .select("data")
            .eq("id", inv_id)
            .eq("user_id", user_id)
            .execute()
        )
        if inv_res.data:
            inv_data           = inv_res.data[0]["data"]
            inv_data["status"] = "paid"
            inv_data["paidAt"] = datetime.utcnow().isoformat()
            _stamp_processor_payment(inv_data, "stripe", session.get("payment_intent") or "",
                                     (session.get("amount_total") or 0) / 100.0)
            db.table("invoices").update({
                "status": "paid",
                "data":   inv_data,
            }).eq("id", inv_id).eq("user_id", user_id).execute()

            # Send receipt — errors caught internally, never blocks webhook response
            amount_cents = session.get("amount_total") or 0
            await _send_receipt(
                db=db, user_id=user_id, inv_id=inv_id, inv_data=inv_data,
                payment_method="stripe",
                transaction_id=session.get("payment_intent") or "",
                amount_paid=amount_cents / 100.0,
            )

    elif event.get("type") == "account.application.deauthorized":
        acct_id = event.get("account") or (event.get("data", {}).get("object", {}) or {}).get("id", "")
        if acct_id:
            db = get_db()
            db.table("user_stripe").update({
                "onboarding_complete": False,
            }).eq("stripe_account_id", acct_id).execute()
            logger.info("Stripe account deauthorized | account=%s", acct_id)

    return {"received": True}


@app.post("/api/stripe/status")
@limiter.limit(GENERAL_LIMIT)
async def stripe_status(body: StripeStatusBody, request: Request, user_id: str = Depends(get_current_user_id)):
    """
    Verify that a Stripe secret key is valid by calling Stripe's Balance endpoint.

    Accepts an optional test_key in the request body — used by the Settings UI
    to check a key before saving it to the database.  If test_key is omitted,
    the key already stored in user_settings is used.

    Returns:
      { connected: true, live: bool, balance: { available: float, currency: str } }
      { connected: false, reason: "no_key" | "invalid_key" | <error> }
    """
    import stripe as _stripe

    db = get_db()
    settings_res  = db.table("user_settings").select("data").eq("user_id", user_id).execute()
    user_settings = settings_res.data[0]["data"] if settings_res.data else {}

    # test_key (legacy pre-save check) > platform key
    sk = (body.test_key or "").strip() or _get_platform_key()
    if not sk:
        return {"connected": False, "reason": "no_key"}

    try:
        _stripe.api_key = sk
        balance = _stripe.Balance.retrieve()
        live    = not sk.startswith("sk_test_")
        avail   = balance.available[0]["amount"] / 100 if balance.available else 0.0
        cur     = (balance.available[0]["currency"] if balance.available else "usd").upper()
        return {"connected": True, "live": live, "balance": {"available": avail, "currency": cur}}
    except _stripe.error.AuthenticationError:
        return {"connected": False, "reason": "invalid_key"}
    except Exception as exc:
        return {"connected": False, "reason": str(exc)[:120]}


@app.post("/api/stripe/create-payment-link")
@limiter.limit(GENERAL_LIMIT)
async def create_payment_link(body: CreatePaymentLinkBody, request: Request, user_id: str = Depends(get_current_user_id)):
    """
    Create a Stripe Payment Link for an invoice and store the URL on the invoice record.

    Security: the invoice is fetched from the database using the authenticated
    user_id — the client cannot forge a different user's invoice or alter the amount.
    The Stripe secret key is fetched from user_settings, never from the request body.

    Returns: { url: str, id: str }
    """
    import stripe as _stripe

    db = get_db()

    # Fetch connected account from dedicated user_stripe table
    stripe_res   = db.table("user_stripe").select("stripe_account_id").eq("user_id", user_id).execute()
    connected_id = stripe_res.data[0]["stripe_account_id"] if stripe_res.data else ""

    sk = _get_platform_key()
    if not sk or not connected_id:
        raise HTTPException(
            status_code=503,
            detail="Stripe not connected — connect your Stripe account in Settings → Online Payments first.",
        )

    effective_sk   = sk
    effective_acct = connected_id

    settings_res  = db.table("user_settings").select("data").eq("user_id", user_id).execute()
    user_settings = settings_res.data[0]["data"] if settings_res.data else {}

    # Fetch invoice from DB (not from the request body — price cannot be manipulated)
    inv_res = (
        db.table("invoices")
        .select("data")
        .eq("id", body.invoice_id)
        .eq("user_id", user_id)
        .execute()
    )
    if not inv_res.data:
        raise HTTPException(status_code=404, detail="Invoice not found")

    inv          = inv_res.data[0]["data"]
    amount_cents = _invoice_total_cents(inv)
    company_name = user_settings.get("companyName", "Construction Platform")
    inv_num      = inv.get("invoiceNum", "")
    inv_id       = body.invoice_id

    try:
        _stripe.api_key = effective_sk

        # Create a one-time price (on connected account if present, else on own account)
        price_params: dict = {
            "unit_amount": amount_cents,
            "currency": "usd",
            "product_data": {
                "name": f"Invoice #{inv_num}" if inv_num else "Invoice Payment",
                "metadata": {"invoice_id": inv_id, "user_id": user_id},
            },
        }
        if effective_acct:
            price_params["stripe_account"] = effective_acct
        price = _stripe.Price.create(**price_params)

        link_params: dict = {
            "line_items": [{"price": price.id, "quantity": 1}],
            "metadata":   {"invoice_id": inv_id, "user_id": user_id},
            "after_completion": {
                "type": "hosted_confirmation",
                "hosted_confirmation": {
                    "custom_message": f"Thank you for your payment to {company_name}."
                },
            },
        }
        if effective_acct:
            link_params["stripe_account"] = effective_acct

        # Attempt to enable ACH (us_bank_account) alongside card.
        # ACH is 0.8% capped at $5 — a significant saving on large invoices.
        # If the Stripe account hasn't enabled ACH, fall back to card-only.
        if body.allow_ach:
            try:
                link = _stripe.PaymentLink.create(
                    payment_method_types=["card", "us_bank_account"],
                    **link_params,
                )
            except _stripe.error.InvalidRequestError:
                # ACH not enabled for this account — create card-only link
                link = _stripe.PaymentLink.create(**link_params)
        else:
            link = _stripe.PaymentLink.create(**link_params)

        # Persist the payment link URL on the invoice so the dashboard can display it
        inv["paymentLink"] = link.url
        db.table("invoices").update({"data": inv}).eq("id", inv_id).eq("user_id", user_id).execute()

        return {"url": link.url, "id": link.id}

    except _stripe.error.AuthenticationError:
        raise HTTPException(
            status_code=401,
            detail="Invalid Stripe key — verify it in Settings → Online Payments",
        )
    except _stripe.error.PermissionError as exc:
        db.table("user_stripe").update({"onboarding_complete": False}).eq("user_id", user_id).execute()
        logger.warning("create_payment_link: account access revoked, cleared flag | user=%s | account=%s | %s", user_id, effective_acct, exc)
        raise HTTPException(
            status_code=503,
            detail="Your Stripe connection was revoked. Reconnect Stripe in Settings → Online Payments to create payment links again.",
        )
    except _stripe.error.StripeError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Stripe error: {getattr(exc, 'user_message', None) or str(exc)}",
        )


@app.post("/api/stripe/webhook/{user_id}")
@limiter.limit("60/minute")
async def stripe_webhook(user_id: str, request: Request):
    """
    Receive Stripe webhook events for a specific user and auto-mark invoices as paid.

    URL pattern: POST /api/stripe/webhook/{user_id}

    This endpoint is intentionally unauthenticated (Stripe cannot send JWTs),
    but it verifies every incoming request using Stripe's HMAC-SHA256 webhook
    signature against the user's stored stripeWebhookSecret.

    How to register:
      Stripe Dashboard → Developers → Webhooks → Add endpoint
      URL: https://api.example.com/api/stripe/webhook/<your-user-id>
      Event: checkout.session.completed

    On a valid checkout.session.completed event, the invoice referenced in
    the Payment Link metadata is updated to status='paid' in Supabase.
    """
    import stripe as _stripe
    import json as _json

    require_uuid(user_id, "user_id")

    payload = await request.body()
    sig     = request.headers.get("stripe-signature", "")

    db = get_db()
    settings_res  = db.table("user_settings").select("data").eq("user_id", user_id).execute()
    user_settings = settings_res.data[0]["data"] if settings_res.data else {}

    webhook_secret = (user_settings.get("stripeWebhookSecret", "") or "").strip() \
        or os.getenv("STRIPE_WEBHOOK_SECRET", "").strip()

    if not webhook_secret:
        # Reject outright — accepting unsigned webhook events is a security risk.
        # The user must configure their Stripe webhook secret in Settings before
        # this endpoint will process any events.
        raise HTTPException(
            status_code=400,
            detail="Webhook secret not configured — add your Stripe webhook secret in Settings first",
        )

    # Full HMAC-SHA256 verification — reject anything that doesn't pass
    try:
        event = _stripe.Webhook.construct_event(payload, sig, webhook_secret)
    except Exception:
        raise HTTPException(
            status_code=400,
            detail="Invalid webhook signature — verify your webhook secret in Settings",
        )

    # Idempotency guard — Stripe retries; without this a retried
    # checkout.session.completed re-emails the receipt and re-stamps paidAt.
    if _webhook_event_seen(db, event.get("id", ""), "stripe_user"):
        return {"received": True, "duplicate": True}

    # ── Handle checkout.session.completed ──────────────────────────────────────
    if event.get("type") == "checkout.session.completed":
        session  = event["data"]["object"]
        metadata = session.get("metadata") or {}
        inv_id   = metadata.get("invoice_id", "")

        # Only process a well-formed entity id — still skip garbage metadata.
        # invoices.id is TEXT ('inv' + Date.now() + rand, schema.sql:71), NOT a
        # UUID; the UUID check that used to be here rejected every real payment.
        # The path param user_id is separately validated by require_uuid() above,
        # which is correct — invoices.user_id genuinely is a UUID.
        import re as _re
        _safe_id_pat = _re.compile(r"^[a-zA-Z0-9_\-]{1,128}$")
        if not inv_id or not _safe_id_pat.match(inv_id):
            logger.warning(
                "stripe_user webhook: rejected checkout.session.completed | "
                "event=%s user=%s invoice_id_len=%d",
                event.get("id", ""), user_id, len(inv_id or ""),
            )
            return {"received": True}

        inv_res = (
            db.table("invoices")
            .select("data")
            .eq("id", inv_id)
            .eq("user_id", user_id)
            .execute()
        )
        if inv_res.data:
            inv_data          = inv_res.data[0]["data"]
            inv_data["status"] = "paid"
            inv_data["paidAt"] = datetime.utcnow().isoformat()
            _stamp_processor_payment(inv_data, "stripe", session.get("payment_intent") or "",
                                     (session.get("amount_total") or 0) / 100.0)
            db.table("invoices").update({
                "status": "paid",
                "data":   inv_data,
            }).eq("id", inv_id).eq("user_id", user_id).execute()

            # Send receipt — errors caught internally, never blocks webhook response
            amount_cents = session.get("amount_total") or 0
            await _send_receipt(
                db=db, user_id=user_id, inv_id=inv_id, inv_data=inv_data,
                payment_method="stripe",
                transaction_id=session.get("payment_intent") or "",
                amount_paid=amount_cents / 100.0,
            )

    return {"received": True}


def _paypal_base_url() -> str:
    """Return the PayPal API base URL based on PAYPAL_MODE env var."""
    mode = os.getenv("PAYPAL_MODE", "sandbox").strip().lower()
    if mode == "live":
        return "https://api-m.paypal.com"
    return "https://api-m.sandbox.paypal.com"


def _paypal_creds() -> tuple[str, str]:
    """Return (client_id, client_secret) from env, or raise 503 if missing."""
    client_id = os.getenv("PAYPAL_CLIENT_ID", "").strip()
    client_secret = os.getenv("PAYPAL_CLIENT_SECRET", "").strip()
    if not client_id or not client_secret:
        raise HTTPException(
            status_code=503,
            detail="PayPal is not configured on this server. Contact support.",
        )
    return client_id, client_secret


async def _paypal_access_token(client: "httpx.AsyncClient") -> str:
    """Exchange client credentials for a PayPal OAuth2 access token."""
    import httpx as _httpx

    client_id, client_secret = _paypal_creds()
    base = _paypal_base_url()

    resp = await client.post(
        f"{base}/v1/oauth2/token",
        data={"grant_type": "client_credentials"},
        auth=(client_id, client_secret),
        headers={"Accept": "application/json"},
        timeout=10.0,
    )
    if resp.status_code != 200:
        raise HTTPException(
            status_code=502,
            detail=f"PayPal auth failed: {resp.text[:200]}",
        )
    return resp.json()["access_token"]


@app.get("/api/paypal/status", response_model=PayPalStatusResponse)
@limiter.limit(GENERAL_LIMIT)
async def paypal_status(request: Request, user_id: str = Depends(get_current_user_id)):
    """
    Return the current PayPal connection state for the authenticated user.

    Reads from the user_paypal table — no PayPal API call is made here.
    Returns connected=false when no row exists for this user.
    """
    db = get_db()
    res = db.table("user_paypal").select("*").eq("user_id", user_id).execute()

    if not res.data:
        return PayPalStatusResponse(connected=False)

    row = res.data[0]
    return PayPalStatusResponse(
        connected=bool(row.get("onboarding_complete")),
        email=row.get("paypal_email"),
        merchant_id=row.get("merchant_id"),
    )


@app.post("/api/paypal/connect/onboard", response_model=PayPalOnboardResponse)
@limiter.limit(GENERAL_LIMIT)
async def paypal_connect_onboard(
    body: PayPalOnboardRequest,
    request: Request,
    user_id: str = Depends(get_current_user_id),
):
    """


    Env vars required: PAYPAL_CLIENT_ID, PAYPAL_CLIENT_SECRET, PAYPAL_MODE
    """

    if not body.email:
        raise HTTPException(
            status_code=422,
            detail="PayPal Business email is required to connect your account.",
        )

    db = get_db()
    db.table("user_paypal").upsert(
        {
            "user_id":             user_id,
            "paypal_email":        body.email,
            "onboarding_complete": True,
        },
        on_conflict="user_id",
    ).execute()

    logger.info("PayPal connected via email | user=%s | email=%s", user_id, body.email)

    # Return an empty onboarding_url — the frontend handles this as an
    # in-place connection (no new tab needed).
    return PayPalOnboardResponse(onboarding_url="")


@app.delete("/api/paypal/connect/disconnect")
@limiter.limit("10/hour")
async def paypal_connect_disconnect(request: Request, user_id: str = Depends(get_current_user_id)):
    """
    Remove the user's PayPal connection row from user_paypal.

    Does NOT revoke the merchant's PayPal account — they keep their PayPal account.
    Existing payment links will remain functional but new orders cannot be created.
    """
    db = get_db()
    db.table("user_paypal").delete().eq("user_id", user_id).execute()
    return {"message": "PayPal disconnected"}


def _paypal_popup_page(cancelled: bool) -> HTMLResponse:
    """
    Self-closing HTML page shown inside PayPal's approval popup after the payer
    returns from PayPal. The parent dashboard polls `popup.closed` and then
    calls /api/paypal/capture-order, so this page only needs to confirm state
    briefly and close itself.
    """
    if cancelled:
        icon, title, msg = "\u274C", "Payment Cancelled", "You can close this window and try again from the invoice."
    else:
        icon, title, msg = "\u2705", "Payment Complete", "Confirming your payment\u2026 this window will close automatically."
    html = (
        '<!DOCTYPE html><html lang="en"><head>'
        '<meta charset="UTF-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>{title} \u2014 Construction Platform</title>'
        '<style>'
        '*{box-sizing:border-box;margin:0;padding:0}'
        'body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;'
        'display:flex;align-items:center;justify-content:center;min-height:100vh;background:#f3f4f6}'
        '.card{background:#fff;border-radius:12px;padding:40px 32px;text-align:center;'
        'max-width:380px;width:100%;box-shadow:0 4px 24px rgba(0,0,0,.08)}'
        '.icon{font-size:48px;margin-bottom:12px}'
        'h1{font-size:20px;font-weight:700;color:#111827;margin:0 0 8px}'
        'p{font-size:14px;color:#6b7280;margin:0;line-height:1.5}'
        '</style></head><body>'
        '<div class="card">'
        f'<div class="icon">{icon}</div>'
        f'<h1>{title}</h1>'
        f'<p>{msg}</p>'
        '</div>'
        '<script>'
        'setTimeout(function(){try{window.close()}catch(e){}},1500);'
        '</script>'
        '</body></html>'
    )
    return HTMLResponse(content=html)


@app.get("/api/paypal/return")
async def paypal_return():
    """
    PayPal approval return_url. Shows a brief confirmation, then auto-closes the
    popup. The opening window's poller detects the close and calls capture-order.
    """
    return _paypal_popup_page(cancelled=False)


@app.get("/api/paypal/cancel")
async def paypal_cancel():
    """
    PayPal approval cancel_url. Same self-closing pattern — on close the parent
    calls capture-order, which returns non-COMPLETED and the UI resets to idle.
    """
    return _paypal_popup_page(cancelled=True)


@app.post("/api/paypal/create-order", response_model=PayPalCreateOrderResponse)
@limiter.limit(GENERAL_LIMIT)
async def paypal_create_order(
    body: PayPalCreateOrderRequest,
    request: Request,
    user_id: str = Depends(get_current_user_id),
):
    """
    Create a PayPal Order v2 on behalf of the authenticated user's merchant account.

    When invoice_id is supplied the amount is fetched from the stored invoice and
    the client-supplied amount is ignored — this prevents price manipulation.
    When no invoice_id is supplied (ad-hoc payment) the client amount is used.

    Returns an order_id and approval_url — the frontend redirects the client
    (the contractor's customer) to the approval_url to complete payment.
    """
    import httpx as _httpx

    db = get_db()
    paypal_res = db.table("user_paypal").select("*").eq("user_id", user_id).execute()

    if not paypal_res.data or not paypal_res.data[0].get("onboarding_complete"):
        raise HTTPException(
            status_code=403,
            detail="PayPal not connected — complete PayPal setup in Settings → Online Payments first.",
        )

    # Security: when an invoice_id is provided, compute the amount server-side
    # from the stored invoice rather than trusting the client-supplied value.
    # This prevents a client from submitting an artificially low amount.
    charge_amount = body.amount
    if body.invoice_id:
        inv_res = (
            db.table("invoices")
            .select("data")
            .eq("id", body.invoice_id)
            .eq("user_id", user_id)
            .limit(1)
            .execute()
        )
        if not inv_res.data:
            raise HTTPException(status_code=404, detail="Invoice not found")
        inv_data = inv_res.data[0].get("data") or {}
        # _invoice_total_cents returns cents; convert back to dollars for PayPal
        charge_amount = round(_invoice_total_cents(inv_data) / 100, 2)

    base = _paypal_base_url()
    api_base = os.getenv("API_BASE_URL", "https://api.example.com").rstrip("/")

    async with _httpx.AsyncClient() as client:
        token = await _paypal_access_token(client)

        order_payload = {
            "intent": "CAPTURE",
            "purchase_units": [
                {
                    "description": body.service_label[:127],  # PayPal max 127 chars
                    "amount": {
                        "currency_code": body.currency.upper(),
                        "value": f"{charge_amount:.2f}",
                    },
                    # Format: "user_id:invoice_id" (or just "user_id" when no invoice_id supplied).
                    # Echoed back in PAYMENT.CAPTURE.COMPLETED for automatic invoice reconciliation.
                    "custom_id": f"{user_id}:{body.invoice_id}" if body.invoice_id else user_id,
                }
            ],
            "application_context": {
                "brand_name": "Construction Platform",
                "user_action": "PAY_NOW",
                # return_url/cancel_url are required — without them PayPal shows
                # "Things don't appear to be working at the moment" after approval.
                # Both point to self-closing HTML pages; the frontend popup closes
                # and its poller then calls /api/paypal/capture-order.
                "return_url": f"{api_base}/api/paypal/return",
                "cancel_url": f"{api_base}/api/paypal/cancel",
            },
        }

        resp = await client.post(
            f"{base}/v2/checkout/orders",
            json=order_payload,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Prefer": "return=representation",
            },
            timeout=15.0,
        )

    if resp.status_code not in (200, 201):
        raise HTTPException(
            status_code=502,
            detail=f"PayPal order creation failed: {resp.text[:200]}",
        )

    data = resp.json()
    order_id = data.get("id", "")
    links = data.get("links", [])
    approval_url = next(
        (lnk["href"] for lnk in links if lnk.get("rel") == "approve"),
        None,
    )
    if not approval_url:
        raise HTTPException(status_code=502, detail="PayPal did not return an approval URL")

    return PayPalCreateOrderResponse(order_id=order_id, approval_url=approval_url)


@app.post("/api/paypal/capture-order", response_model=PayPalCaptureResponse)
@limiter.limit(GENERAL_LIMIT)
async def paypal_capture_order(
    body: PayPalCaptureRequest,
    request: Request,
    user_id: str = Depends(get_current_user_id),
):
    """
    Capture a PayPal Order after the payer has approved it.

    The frontend calls this after the payer returns from PayPal's approval_url.
    On success, returns the transaction status, PayPal transaction ID, and captured amount.

    The captured amount is sourced from PayPal's response (not the original order) —
    this guards against any client-side manipulation of the displayed amount.
    """
    import httpx as _httpx

    base = _paypal_base_url()

    async with _httpx.AsyncClient() as client:
        token = await _paypal_access_token(client)

        resp = await client.post(
            f"{base}/v2/checkout/orders/{body.order_id}/capture",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            timeout=15.0,
        )

    if resp.status_code not in (200, 201):
        raise HTTPException(
            status_code=502,
            detail=f"PayPal capture failed: {resp.text[:200]}",
        )

    data = resp.json()
    status = data.get("status", "UNKNOWN")

    # Extract transaction ID and amount from the first capture unit
    captures = (
        data.get("purchase_units", [{}])[0]
        .get("payments", {})
        .get("captures", [{}])
    )
    capture = captures[0] if captures else {}
    transaction_id = capture.get("id", "")
    amount = float(capture.get("amount", {}).get("value", 0))

    return PayPalCaptureResponse(
        status=status,
        transaction_id=transaction_id,
        amount=amount,
    )


@app.post("/api/paypal/webhook")
@limiter.limit("60/minute")
async def paypal_webhook(request: Request):
    """
    Receive PayPal Webhook events and act on them.

    This endpoint is intentionally unauthenticated (PayPal cannot send JWTs),
    but every incoming request is verified using PayPal's signature verification
    API before any action is taken.  The PAYPAL_WEBHOOK_ID env var must be set;
    without it, all requests are rejected with 400.

    How to register:
      PayPal Developer Dashboard → My Apps → [App] → Webhooks → Add Webhook
      URL: https://api.example.com/api/paypal/webhook
      Events: PAYMENT.CAPTURE.COMPLETED, PAYMENT.CAPTURE.DENIED,
              CHECKOUT.ORDER.APPROVED

    Event handling:
      PAYMENT.CAPTURE.COMPLETED — parses custom_id as "user_id:invoice_id"
        and marks the invoice as paid in Supabase.  Falls back to logging
        only when no invoice_id is present (legacy orders).
      PAYMENT.CAPTURE.DENIED    — logs the failure with transaction ID.
      CHECKOUT.ORDER.APPROVED   — logs the approval with order ID.

    Returns {"status": "ok"} on success, 400 on verification failure.
    """
    import httpx as _httpx
    import json as _json

    webhook_id = os.getenv("PAYPAL_WEBHOOK_ID", "").strip()
    if not webhook_id:
        raise HTTPException(
            status_code=400,
            detail="PayPal webhook not configured — set PAYPAL_WEBHOOK_ID env var",
        )

    payload_bytes = await request.body()

    # PayPal webhook verification headers
    transmission_id   = request.headers.get("paypal-transmission-id", "")
    transmission_time = request.headers.get("paypal-transmission-time", "")
    cert_url          = request.headers.get("paypal-cert-url", "")
    auth_algo         = request.headers.get("paypal-auth-algo", "")
    transmission_sig  = request.headers.get("paypal-transmission-sig", "")

    if not all([transmission_id, transmission_time, cert_url, auth_algo, transmission_sig]):
        raise HTTPException(status_code=400, detail="Missing PayPal webhook signature headers")

    try:
        event_body = _json.loads(payload_bytes)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    # Verify signature via PayPal's verification API
    base = _paypal_base_url()
    try:
        client_id, client_secret = _paypal_creds()
    except HTTPException:
        raise HTTPException(status_code=400, detail="PayPal credentials not configured on server")

    async with _httpx.AsyncClient() as client:
        try:
            token = await _paypal_access_token(client)
            verify_resp = await client.post(
                f"{base}/v1/notifications/verify-webhook-signature",
                json={
                    "auth_algo":         auth_algo,
                    "cert_url":          cert_url,
                    "transmission_id":   transmission_id,
                    "transmission_sig":  transmission_sig,
                    "transmission_time": transmission_time,
                    "webhook_id":        webhook_id,
                    "webhook_event":     event_body,
                },
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type":  "application/json",
                },
                timeout=10.0,
            )
        except Exception as exc:
            logger.error("PayPal webhook verification network error: %s", exc)
            raise HTTPException(status_code=400, detail="PayPal signature verification failed")

    if verify_resp.status_code != 200:
        logger.error(
            "PayPal webhook verify API error | status=%d | body=%s",
            verify_resp.status_code, verify_resp.text[:200],
        )
        raise HTTPException(status_code=400, detail="PayPal webhook signature verification failed")

    if verify_resp.json().get("verification_status") != "SUCCESS":
        logger.warning(
            "PayPal webhook rejected | verification_status=%s",
            verify_resp.json().get("verification_status"),
        )
        raise HTTPException(status_code=400, detail="Invalid PayPal webhook signature")

    # Idempotency guard — PayPal also retries on non-2xx responses; without
    # this a retried PAYMENT.CAPTURE.COMPLETED re-emails the receipt and
    # re-stamps invoice.paidAt.
    db = get_db()
    if _webhook_event_seen(db, event_body.get("id", ""), "paypal"):
        return {"status": "ok", "duplicate": True}

    # ── Dispatch event ──────────────────────────────────────────────────────────
    event_type = event_body.get("event_type", "")
    resource   = event_body.get("resource", {})

    if event_type == "PAYMENT.CAPTURE.COMPLETED":
        transaction_id = resource.get("id", "")
        amount_val     = resource.get("amount", {}).get("value", "?")
        raw_custom_id  = resource.get("custom_id", "")

        # Parse "user_id:invoice_id" (or legacy bare "user_id")
        if ":" in raw_custom_id:
            uid, inv_id = raw_custom_id.split(":", 1)
        else:
            uid, inv_id = raw_custom_id, ""

        logger.info(
            "PayPal PAYMENT.CAPTURE.COMPLETED | transaction=%s | amount=%s | user=%s | invoice=%s",
            transaction_id, amount_val, uid, inv_id or "n/a",
        )

        if uid and inv_id:
            # Full reconciliation — mark the specific invoice as paid
            db = get_db()
            inv_res = (
                db.table("invoices")
                .select("id, data")
                .eq("id", inv_id)
                .eq("user_id", uid)
                .execute()
            )
            if inv_res.data:
                inv_data = inv_res.data[0]["data"]
                inv_data["status"] = "paid"
                inv_data["paidAt"] = datetime.utcnow().isoformat()
                try:
                    _pp_amt = float(amount_val)
                except (ValueError, TypeError):
                    _pp_amt = 0.0
                _stamp_processor_payment(inv_data, "paypal", transaction_id, _pp_amt)
                db.table("invoices").update({
                    "status": "paid",
                    "data":   inv_data,
                }).eq("id", inv_id).eq("user_id", uid).execute()
                logger.info(
                    "PayPal PAYMENT.CAPTURE.COMPLETED | invoice=%s marked paid | transaction=%s",
                    inv_id, transaction_id,
                )

                # Send receipt — errors caught internally, never blocks webhook response
                try:
                    paypal_amount = float(amount_val) if amount_val != "?" else 0.0
                except (ValueError, TypeError):
                    paypal_amount = 0.0
                await _send_receipt(
                    db=db, user_id=uid, inv_id=inv_id, inv_data=inv_data,
                    payment_method="paypal",
                    transaction_id=transaction_id,
                    amount_paid=paypal_amount,
                )
            else:
                logger.warning(
                    "PayPal PAYMENT.CAPTURE.COMPLETED | invoice=%s not found for user=%s",
                    inv_id, uid,
                )
        elif uid:
            logger.info(
                "PayPal PAYMENT.CAPTURE.COMPLETED | user=%s | no invoice_id in custom_id "
                "— manual reconciliation required",
                uid,
            )

    elif event_type == "PAYMENT.CAPTURE.DENIED":
        transaction_id = resource.get("id", "")
        logger.warning(
            "PayPal PAYMENT.CAPTURE.DENIED | transaction=%s | resource=%s",
            transaction_id, str(resource)[:300],
        )

    elif event_type == "CHECKOUT.ORDER.APPROVED":
        order_id = resource.get("id", "")
        logger.info("PayPal CHECKOUT.ORDER.APPROVED | order_id=%s", order_id)

    else:
        logger.info("PayPal webhook | unhandled event_type=%s", event_type)

    return {"status": "ok"}


# ── Generic CRUD Factory ───────────────────────────────────────────────────────
# Most entities share the same pattern: list / get / create / update / delete.
# We extract key indexed columns (id, user_id, status, etc.) and store the
# full JS object in the `data` JSONB column.  This means the dashboard can
# read/write the exact same shape it already uses with localStorage.


def _upsert(table: str, row: dict) -> dict:
    db = get_db()
    res = db.table(table).upsert(row).execute()
    return res.data[0] if res.data else row


# ── Settings ───────────────────────────────────────────────────────────────────

@app.get("/api/settings")
@limiter.limit(GENERAL_LIMIT)
async def get_settings(request: Request, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org)):
    db = get_db()
    res = db.table("user_settings").select("data").eq("user_id", user_id).execute()
    if res.data:
        return res.data[0]["data"]
    # No personal settings row yet — if the caller is an org member (not the owner),
    # return the owner's settings as defaults so the new member sees company info,
    # invoice templates, tax rates, etc. without having to re-enter everything.
    if org and org.get("owner_user_id") and org["owner_user_id"] != user_id:
        owner_res = db.table("user_settings").select("data").eq("user_id", org["owner_user_id"]).execute()
        if owner_res.data:
            return _strip_settings_credentials(owner_res.data[0]["data"])
    return {}

@app.put("/api/settings")
@limiter.limit(GENERAL_LIMIT)
async def save_settings(request: Request, body: SettingsBody, user_id: str = Depends(get_current_user_id)):
    after = body.model_dump()

    # Read prior settings so the memory event can carry a structural diff
    # (key names, not values). Best-effort — a read failure just yields a
    # before-state of {} and the diff records every after-key as 'added'.
    before: dict = {}
    try:
        existing = (
            get_db().table("user_settings")
            .select("data").eq("user_id", user_id).execute()
        )
        if existing.data:
            before = existing.data[0].get("data") or {}
    except Exception:
        before = {}

    _upsert("user_settings", {"user_id": user_id, "data": after})


    return {"ok": True}


# ── Counters (auto-increment for invoice/job/quote/request numbers) ────────────

_VALID_COUNTER_KEYS = {"invoice_num", "job_num", "quote_num", "req_num"}

@app.get("/api/counter/{key}")
@limiter.limit(GENERAL_LIMIT)
async def get_next_counter(request: Request, key: str, user_id: str = Depends(get_current_user_id)):
    """
    Atomically increment and return the next number for a given key.
    Keys: 'invoice_num', 'job_num', 'quote_num', 'req_num'
    """
    if key not in _VALID_COUNTER_KEYS:
        raise HTTPException(status_code=400, detail=f"Invalid counter key '{key}'. Allowed: {sorted(_VALID_COUNTER_KEYS)}")
    db = get_db()
    # Atomic increment via Postgres RPC — prior SELECT→+1→UPDATE had a TOCTOU
    # race where two concurrent invoice creates could read the same value and
    # return duplicate invoice_num. next_counter() does the upsert in a single
    # statement under row-level locking, so concurrent callers serialize.
    # Defined in supabase/schema.sql: next_counter(p_user uuid, p_key text).
    try:
        res = db.rpc("next_counter", {"p_user": user_id, "p_key": key}).execute()
    except Exception as exc:
        logger.error("next_counter rpc failed | user=%s | key=%s | err=%s", user_id, key, exc)
        raise HTTPException(status_code=500, detail="Counter unavailable")

    # Supabase returns scalar SQL results as the raw value in .data
    next_val = res.data if isinstance(res.data, int) else (
        res.data[0] if isinstance(res.data, list) and res.data else None
    )
    if next_val is None:
        raise HTTPException(status_code=500, detail="Counter returned no value")
    return {"key": key, "value": int(next_val)}


_WS_AUDIT_ALLOWED_EVENTS = {
    "ws_project_created", "ws_template_applied",
    "ws_module_enabled",  "ws_module_disabled", "ws_modules_reordered",
    "ws_document_created", "ws_document_deleted", "ws_document_status_changed",
    "ws_health_recalculated", "ws_workspace_healed",
    "ws_phase_added",     "ws_phase_updated",     "ws_phase_deleted",
    "ws_milestone_added", "ws_milestone_updated", "ws_milestone_deleted",
    "ws_schedule_updated",
}

# Events surfaced in the Project Workspace "Recent Activity" feed. A subset of the
# allowed set — health/heal are internal bookkeeping and stay out of the UI feed,
# but are still accepted and logged above.
_WS_AUDIT_FEED_EVENTS = _WS_AUDIT_ALLOWED_EVENTS - {"ws_health_recalculated", "ws_workspace_healed"}

@app.post("/api/audit-events")
@limiter.limit(GENERAL_LIMIT)
async def ingest_audit_events(
    body: AuditEventBatch,
    request: Request,
    user_id: str = Depends(get_current_user_id),
    org: dict | None = Depends(get_caller_org),
):
    """
    Receive client-side workspace audit events, log them server-side AND persist
    the UI-relevant ones to the workspace_events table so the Project Workspace
    "Recent Activity" feed is server-driven (survives device changes, shared
    across org members). Returns { accepted: N } — count of well-formed events.
    """
    def _strip_newlines(v: str) -> str:
        """Remove CR/LF from log field values to prevent log injection."""
        return str(v).replace("\r", "").replace("\n", " ").strip()

    accepted = 0
    feed_rows: list[dict] = []
    org_id = org["id"] if org else None
    for evt in body.events[:50]:  # hard cap: 50 per request
        event_key = evt.get("event", "")
        if event_key not in _WS_AUDIT_ALLOWED_EVENTS:
            continue  # reject unknown event types
        actor      = _strip_newlines(evt.get("actor", ""))
        project_id = _strip_newlines(str(evt.get("projectId") or ""))
        detail     = evt.get("detail") if isinstance(evt.get("detail"), dict) else {}
        audit_logger.info(
            "WORKSPACE_EVENT %s | user=%s | client_actor=%s | project=%s | %s",
            event_key,
            user_id,
            actor,
            project_id,
            detail,
        )
        accepted += 1
        # Persist only feed-relevant events tied to a project.
        if event_key in _WS_AUDIT_FEED_EVENTS and project_id:
            row = {
                "user_id":    user_id,
                "org_id":     org_id,
                "project_id": project_id[:128],
                "event":      event_key[:64],
                "actor":      actor[:120],
                "detail":     detail,
            }
            ts = evt.get("ts")
            if isinstance(ts, str) and ts:
                row["occurred_at"] = ts[:40]  # client ISO timestamp preserves ordering
            feed_rows.append(row)

    if feed_rows:
        # Best-effort — never fail the drain because the feed insert hiccuped.
        try:
            get_db().table("workspace_events").insert(feed_rows).execute()
        except Exception as exc:
            logger.warning("workspace_events insert failed | user=%s | %s", user_id, type(exc).__name__)

    return {"accepted": accepted}


@app.get("/api/workspace-events")
@limiter.limit(GENERAL_LIMIT)
async def list_workspace_events(
    request: Request,
    project_id: str,
    limit: int = 30,
    user_id: str = Depends(get_current_user_id),
    org: dict | None = Depends(get_caller_org),
):
    """
    Recent activity for one project — the server-driven source for the Project
    Workspace "Recent Activity" feed. Org-aware: an org member sees events from
    every member on the shared project; a solo user sees only their own.
    """
    if not project_id or len(project_id) > 128 or not _re.match(r"^[A-Za-z0-9_\-]+$", project_id):
        raise HTTPException(status_code=400, detail="Invalid project_id")
    limit = max(1, min(int(limit or 30), 100))

    db = get_db()
    q = db.table("workspace_events").select("*").eq("project_id", project_id)
    if org:
        # Own rows (may predate the org and carry null org_id) OR any org row.
        q = q.or_(f"org_id.eq.{org['id']},user_id.eq.{user_id}")
    else:
        q = q.eq("user_id", user_id)
    try:
        rows = q.order("occurred_at", desc=True).limit(limit).execute().data or []
    except Exception as exc:
        logger.warning("workspace_events read failed | user=%s | %s", user_id, type(exc).__name__)
        raise HTTPException(status_code=500, detail="Could not load activity")
    return rows


# ── Project Groups + Tasks ────────────────────────────────────────────────────
# The dashboard stores groups with nested tasks in localStorage.
# On migration we flatten them to separate tables.

@app.get("/api/groups")
@limiter.limit(GENERAL_LIMIT)
async def list_groups(request: Request, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org)):
    rows = _list_org_aware("project_groups", user_id, org["id"] if org else None)
    return [r["data"] for r in rows if r.get("data")]

@app.post("/api/groups")
@limiter.limit(GENERAL_LIMIT)
async def save_group(request: Request, body: GroupBody, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org)):
    data = body.model_dump()
    owner_id, record_org_id = _preserve_ownership("project_groups", data["id"], user_id, org["id"] if org else None)
    row = {
        "id": data["id"],
        "user_id": owner_id,
        "org_id": record_org_id,
        "name": data.get("name", ""),
        "color": data.get("color", ""),
        "collapsed": data.get("collapsed", False),
        "sort_order": data.get("sort_order", 0),
        "data": data,
    }
    return _upsert("project_groups", row)

@app.delete("/api/groups/{group_id}")
@limiter.limit(GENERAL_LIMIT)
async def delete_group(request: Request, group_id: str, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org)):
    # Group IDs use 'g'+timestamp format (e.g. g1748373823456), not UUIDs.
    require_safe_id(group_id, "group_id")
    if org and org.get("owner_user_id") != user_id:
        _chk = get_db().table("project_groups").select("id, user_id, org_id").eq("id", group_id).execute()
        _row = (_chk.data or [None])[0]
        if _row and _row.get("org_id") == org["id"] and _row.get("user_id") != user_id and not _can_access(user_id, org, "jobs", "delete"):
            raise HTTPException(status_code=403, detail="Only the person who created this list, or an owner, admin or project manager, can delete it")
    res = _delete_org_aware("project_groups", group_id, user_id, org["id"] if org else None)
    if org:
        _broadcast_org_change(org["id"], "groups", "delete", [{"id": group_id}], user_id)
    return res

@app.get("/api/tasks")
@limiter.limit(GENERAL_LIMIT)
async def list_tasks(request: Request, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org)):
    return _list_org_aware("tasks", user_id, org["id"] if org else None)

@app.post("/api/tasks")
@limiter.limit(GENERAL_LIMIT)
async def save_task(request: Request, body: SimpleEntityBody, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org)):
    data = body.model_dump()
    owner_id, record_org_id = _preserve_ownership("tasks", data["id"], user_id, org["id"] if org else None)
    row = {
        "id": data["id"],
        "user_id": owner_id,
        "org_id": record_org_id,
        "group_id": data.get("groupId"),
        "status": data.get("status", "not-started"),
        "priority": data.get("pri", "none"),
        "sort_order": data.get("sort_order", 0),
        "data": data,
    }
    return _upsert("tasks", row)

@app.delete("/api/tasks/{task_id}")
@limiter.limit(GENERAL_LIMIT)
async def delete_task(request: Request, task_id: str, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org)):
    require_safe_id(task_id, "task_id")
    # Unused by the SPA (tasks live inside project_groups) but reachable — keep it
    # to the same "leads delete" rule as everything else.
    if org and org.get("owner_user_id") != user_id and not _can_access(user_id, org, "jobs", "delete"):
        raise HTTPException(status_code=403, detail="You don't have permission to delete tasks")
    return _delete_org_aware("tasks", task_id, user_id, org["id"] if org else None)


# ── Requests ──────────────────────────────────────────────────────────────────

@app.get("/api/requests")
@limiter.limit(GENERAL_LIMIT)
async def list_requests(request: Request, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org)):
    rows = _list_org_aware("requests", user_id, org["id"] if org else None)
    return [r["data"] for r in rows]

@app.get("/api/requests/{req_id}")
@limiter.limit(GENERAL_LIMIT)
async def get_request(request: Request, req_id: str, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org)):
    require_safe_id(req_id, "req_id")
    return _get_one_org_aware("requests", req_id, user_id, org["id"] if org else None)["data"]

@app.post("/api/requests")
@limiter.limit(GENERAL_LIMIT)
async def create_request(request: Request, body: RequestBody, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org)):
    _assert_can_write("requests", user_id, org, "edit")
    data = body.model_dump()
    owner_id, record_org_id = _preserve_ownership("requests", data["id"], user_id, org["id"] if org else None)
    data = _settle_record_number("requests", data["id"], data, user_id, org["id"] if org else None)
    row = {
        "id": data["id"],
        "user_id": owner_id,
        "org_id": record_org_id,
        "req_num": data.get("reqNum"),
        "status": data.get("status", "new"),
        "data": data,
    }
    saved = _upsert("requests", row)["data"]
    return saved

@app.put("/api/requests/{req_id}")
@limiter.limit(GENERAL_LIMIT)
async def update_request(request: Request, req_id: str, body: RequestBody, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org)):
    require_safe_id(req_id, "req_id")
    _assert_can_write("requests", user_id, org, "edit")
    data = body.model_dump()
    owner_id, record_org_id = _preserve_ownership("requests", req_id, user_id, org["id"] if org else None)
    data = _settle_record_number("requests", req_id, data, user_id, org["id"] if org else None)
    row = {
        "id": req_id,
        "user_id": owner_id,
        "org_id": record_org_id,
        "req_num": data.get("reqNum"),
        "status": data.get("status", "new"),
        "data": data,
    }
    saved = _upsert("requests", row)["data"]
    return saved

@app.delete("/api/requests/{req_id}")
@limiter.limit(GENERAL_LIMIT)
async def delete_request(request: Request, req_id: str, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org)):
    require_safe_id(req_id, "req_id")
    res = _delete_org_aware("requests", req_id, user_id, org["id"] if org else None)
    if org:
        _broadcast_org_change(org["id"], "requests", "delete", [{"id": req_id}], user_id)
    return res


# ── Invoices ──────────────────────────────────────────────────────────────────

@app.get("/api/invoices")
@limiter.limit(GENERAL_LIMIT)
async def list_invoices(request: Request, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org), role: str = Depends(get_caller_role)):
    rows = _list_org_aware("invoices", user_id, org["id"] if org else None, caller_role=role)
    result = []
    for r in rows:
        inv = dict(r.get("data") or {})
        if r.get("public_token"):
            inv["public_token"] = r["public_token"]
        result.append(inv)
    return result

@app.get("/api/invoices/{inv_id}")
@limiter.limit(GENERAL_LIMIT)
async def get_invoice(request: Request, inv_id: str, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org)):
    require_safe_id(inv_id, "inv_id")
    r = _get_one_org_aware("invoices", inv_id, user_id, org["id"] if org else None)
    inv = dict(r.get("data") or {})
    if r.get("public_token"):
        inv["public_token"] = r["public_token"]
    return inv

@app.post("/api/invoices")
@limiter.limit(GENERAL_LIMIT)
async def create_invoice(request: Request, body: InvoiceBody, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org)):
    _assert_can_write("invoices", user_id, org, "edit")
    data = body.model_dump()
    # This route upserts by id. If the invoice already exists it must be the
    # caller's or their company's (it used to be re-stamped to whoever sent its
    # id), its owner is kept, and a payment it holds is kept unless this save
    # shows it knew about it (invoice_guard.py), exactly as on PUT and sync.
    owner_id, record_org_id = _preserve_ownership("invoices", data["id"], user_id, org["id"] if org else None)
    _stored = get_db().table("invoices").select("data").eq("id", data["id"]).execute()
    data, _ = _keep_invoice_payment((_stored.data[0].get("data") or {}) if _stored.data else None, data)
    data = _settle_record_number("invoices", data["id"], data, user_id, org["id"] if org else None)
    row = {
        "id": data["id"],
        "user_id": owner_id,
        "org_id": record_org_id,
        "invoice_num": data.get("invoiceNum"),
        "status": data.get("status", "draft"),
        "issued_date": data.get("issuedDate") or None,
        "data": data,
    }
    saved = _upsert("invoices", row)["data"]
    return saved

@app.put("/api/invoices/{inv_id}")
@limiter.limit(GENERAL_LIMIT)
async def update_invoice(request: Request, inv_id: str, body: InvoiceBody, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org)):
    require_safe_id(inv_id, "inv_id")
    _assert_can_write("invoices", user_id, org, "edit")
    data = body.model_dump()
    owner_id, record_org_id = _preserve_ownership("invoices", inv_id, user_id, org["id"] if org else None)

    # Preserve backend-written tracking fields the frontend may not have in
    # its local copy — firstViewedAt is stamped by /view and would otherwise
    # be wiped on the next bgSync from the dashboard.
    db = get_db()
    existing = db.table("invoices").select("data").eq("id", inv_id).execute()
    existing_data = existing.data[0].get("data") or {} if existing.data else {}
    # A payment the server holds is kept unless this save shows it knew about it
    # (invoice_guard.py). The app does not use this route, but anyone with a
    # login can call it.
    data, _ = _keep_invoice_payment(existing_data, data)
    for field in ("firstViewedAt",):
        if existing_data.get(field) and not data.get(field):
            data[field] = existing_data[field]
    data = _settle_record_number("invoices", inv_id, data, user_id, org["id"] if org else None)

    new_status = data.get("status", "draft")
    row = {
        "id": inv_id,
        "user_id": owner_id,
        "org_id": record_org_id,
        "invoice_num": data.get("invoiceNum"),
        "status": new_status,
        "issued_date": data.get("issuedDate") or None,
        "data": data,
    }
    saved = _upsert("invoices", row)["data"]

    # Cancelled invoices: revoke the public link so old shared URLs stop working.
    # Atomic scrub of both the typed column and the mirrored copy in data JSONB.
    if new_status == "cancelled":
        try:
            data.pop("public_token", None)
            db.table("invoices").update({"public_token": None, "data": data}).eq("id", inv_id).execute()
            if isinstance(saved, dict):
                saved.pop("public_token", None)
            logger.info("invoice_update: nulled public_token on cancel | invoice=%s | user=%s", inv_id, user_id)
        except Exception as exc:
            logger.warning("invoice_update: failed to null public_token on cancel | invoice=%s | %s", inv_id, exc)

    return saved

@app.delete("/api/invoices/{inv_id}")
@limiter.limit(GENERAL_LIMIT)
async def delete_invoice(request: Request, inv_id: str, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org)):
    require_safe_id(inv_id, "inv_id")
    res = _delete_org_aware("invoices", inv_id, user_id, org["id"] if org else None)
    if org:
        _broadcast_org_change(org["id"], "invoices", "delete", [{"id": inv_id}], user_id)
    return res


@app.post("/api/invoices/{inv_id}/reset-view-tracking")
@limiter.limit(GENERAL_LIMIT)
async def reset_invoice_view_tracking(request: Request, inv_id: str, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org)):
    """Clear firstViewedAt on an invoice so the next public open re-fires the owner notification."""
    require_safe_id(inv_id, "inv_id")
    db = get_db()

    query = db.table("invoices").select("id, user_id, org_id, data").eq("id", inv_id)
    res = query.execute()
    if not res.data:
        raise HTTPException(status_code=404, detail="Invoice not found")

    row = res.data[0]
    caller_org_id = org["id"] if org else None
    if row["user_id"] != user_id and (not caller_org_id or row.get("org_id") != caller_org_id):
        raise HTTPException(status_code=404, detail="Invoice not found")

    data = row.get("data") or {}
    data.pop("firstViewedAt", None)
    db.table("invoices").update({"data": data}).eq("id", inv_id).execute()
    logger.info("reset_invoice_view_tracking | invoice=%s | user=%s", inv_id, user_id)
    return {"reset": True}


@app.get("/api/invoices/{inv_id}/views")
@limiter.limit(GENERAL_LIMIT)
async def list_invoice_views(request: Request, inv_id: str, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org)):
    """Return public-link view history for an invoice (most recent first, capped at 100).

    Backs the "Last opened on …" indicator and the per-invoice view audit log.
    """
    require_safe_id(inv_id, "inv_id")
    db = get_db()

    inv_res = db.table("invoices").select("id, user_id, org_id").eq("id", inv_id).execute()
    if not inv_res.data:
        raise HTTPException(status_code=404, detail="Invoice not found")
    inv_row = inv_res.data[0]
    caller_org_id = org["id"] if org else None
    if inv_row["user_id"] != user_id and (not caller_org_id or inv_row.get("org_id") != caller_org_id):
        raise HTTPException(status_code=404, detail="Invoice not found")

    try:
        res = (
            db.table("invoice_views")
            .select("viewed_at, ip_hash, user_agent")
            .eq("invoice_id", inv_id)
            .order("viewed_at", desc=True)
            .limit(100)
            .execute()
        )
        rows = res.data or []
    except Exception as exc:
        # Graceful fallback for schema drift (e.g. invoice_views table missing in
        # a freshly-provisioned environment). The "Last opened on …" surface is
        # non-critical, so hiding it is preferable to returning 500.
        logger.warning("list_invoice_views: query failed | invoice=%s | %s", inv_id, exc)
        rows = []
    return {
        "count":      len(rows),
        "last_viewed_at": rows[0]["viewed_at"] if rows else None,
        "views":      rows,
    }


# ── Job Photo Storage ─────────────────────────────────────────────────────────
# IMPORTANT: these three routes must be registered BEFORE GET /api/jobs/{job_id}
# so FastAPI does not swallow "photos" as a job_id path parameter.
#
# The frontend uploads job photos directly to Supabase Storage — the backend
# only mints short-lived upload URLs and long-lived (1-year) download URLs.
# The download URL is stored on the attachment object and synced via bgSync,
# making photos visible on any device without any binary passing through the API.
#
# Prerequisite: create a private bucket named "job-photos" in the Supabase
# Storage dashboard before these endpoints are first called.

def _normalize_storage_url(url: str) -> str:
    """Collapse accidental '//' in the path portion of a Supabase Storage URL.

    supabase-py 2.9.x's create_signed_upload_url concatenates the storage base
    URL and the path with a leading slash, producing '.../storage/v1//object/
    upload/sign/<bucket>/<path>'. Supabase's storage router then fails to parse
    the bucket from the malformed path and returns 404 'Bucket not found',
    even when the bucket exists. Fix it before handing the URL to the client.
    """
    if not url:
        return url
    if "://" in url:
        scheme, rest = url.split("://", 1)
        return scheme + "://" + _re.sub(r"/{2,}", "/", rest)
    return _re.sub(r"/{2,}", "/", url)


def _is_storage_duplicate(exc: Exception) -> bool:
    """True when Supabase Storage refused a signed upload because the object is already there."""
    msg = str(exc)
    return (
        "Duplicate" in msg
        or "already exists" in msg.lower()
        or "'statusCode': 409" in msg
        or ("'statusCode': 400" in msg and "duplicate" in msg.lower())
    )


def _create_signed_upload_url_replacing(db, bucket: str, storage_path: str):
    """
    Wrap `create_signed_upload_url` with replace-on-duplicate semantics.

    """
    try:
        return db.storage.from_(bucket).create_signed_upload_url(storage_path)
    except Exception as exc:
        msg = str(exc)
        is_duplicate = (
            "Duplicate" in msg
            or "already exists" in msg.lower()
            or "'statusCode': 409" in msg
            or "'statusCode': 400" in msg and "duplicate" in msg.lower()
        )
        if not is_duplicate:
            raise
        try:
            db.storage.from_(bucket).remove([storage_path])
        except Exception as rm_exc:
            logger.warning(
                "_create_signed_upload_url_replacing: pre-replace remove failed | bucket=%s | path=%s | %s",
                bucket, storage_path, rm_exc,
            )
        return db.storage.from_(bucket).create_signed_upload_url(storage_path)


def _file_gate(table: str | None, record_id: str, user_id: str, org: dict | None, need: str) -> None:
    if table is None or not org or org.get("owner_user_id") == user_id:
        return
    if need == "edit":
        _assert_can_write(table, user_id, org, "edit")
        return
    domain = _TABLE_TO_DOMAIN.get(table)
    if not domain or _can_access(user_id, org, domain, "view") or _can_access(user_id, org, domain, "edit"):
        return
    try:
        rows = get_db().table(table).select("user_id").eq("id", record_id).limit(1).execute().data or []
    except Exception as exc:
        logger.error("file gate ownership read failed (%s): %s: %s", table, type(exc).__name__, exc)
        raise HTTPException(status_code=503, detail="Could not verify this file — please try again")
    if rows and rows[0].get("user_id") == user_id:
        return
    raise HTTPException(status_code=403, detail="You don't have permission to open this file")


def _file_path_gate(storage_path: str, user_id: str, org: dict | None, segment: str, need: str) -> None:
    prefix = f"org-{org['id']}" if org else f"user-{user_id}"
    hit = file_guard.parse(storage_path, prefix, segment)
    if hit is None:
        raise HTTPException(status_code=403, detail="Access denied")
    _file_gate(hit["table"], hit["record_id"], user_id, org, need)


@app.post("/api/jobs/photos/upload-url")
@limiter.limit(GENERAL_LIMIT)
async def job_photo_upload_url(
    request: Request,
    body: JobPhotoUploadUrlRequest,
    user_id: str = Depends(get_current_user_id),
    org: dict | None = Depends(get_caller_org),
):
    """
    Generate a short-lived signed upload URL for a job photo.
    The frontend PUTs the compressed JPEG directly to Supabase Storage.
    """
    prefix = f"org-{org['id']}" if org else f"user-{user_id}"
    _file_gate("jobs", body.job_id, user_id, org, "edit")
    # Strip any non-ASCII-safe character (macOS screenshot filenames contain
    # U+202F NARROW NO-BREAK SPACE which URL-encodes to %E2%80%AF and makes
    # Supabase's storage router return 404 "Bucket not found" on upload).
    safe_name = _re.sub(r"[^\w.\-]+", "_", body.file_name or "photo.jpg").lower().lstrip(".")
    safe_name = _re.sub(r"\.{2,}", ".", safe_name).lstrip(".")
    if "." not in safe_name:
        safe_name += ".jpg"
    storage_path = f"{prefix}/job-photos/{body.job_id}/{body.photo_id}/{safe_name}"

    db = get_db()
    try:
        result = db.storage.from_("job-photos").create_signed_upload_url(storage_path)
        if isinstance(result, dict):
            upload_url = result.get("signedURL") or result.get("signed_url")
        else:
            upload_url = getattr(result, "signed_url", None) or getattr(result, "signedURL", None)
        if not upload_url:
            raise ValueError(f"Unexpected storage response: {result}")
        upload_url = _normalize_storage_url(upload_url)
    except Exception as exc:
        if _is_storage_duplicate(exc):
            # The object is already in storage: an earlier upload of this same
            # file id landed and the client never heard back. The path is built
            # from the caller's own prefix and a per-pick id, so this can only
            # describe the caller's own earlier upload. Answer "already there"
            # so the retry can finish instead of failing forever.
            return {"exists": True, "storage_path": storage_path}
        logger.error("Job photo upload-url error: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to generate upload URL")

    return {"upload_url": upload_url, "storage_path": storage_path}


@app.post("/api/jobs/photos/download-url")
@limiter.limit(GENERAL_LIMIT)
async def job_photo_download_url(
    request: Request,
    body: JobPhotoStoragePathRequest,
    user_id: str = Depends(get_current_user_id),
    org: dict | None = Depends(get_caller_org),
):
    """
    Generate a 1-year signed download URL for a job photo.
    Called after a successful upload; the URL is stored on the attachment and
    synced via bgSync so it is available on every device.
    """
    prefix = f"org-{org['id']}" if org else f"user-{user_id}"
    if not body.storage_path.startswith(prefix + "/job-photos/"):
        raise HTTPException(status_code=403, detail="Access denied")
    _file_path_gate(body.storage_path, user_id, org, "job-photos", "view")

    db = get_db()
    try:
        result = db.storage.from_("job-photos").create_signed_url(body.storage_path, 31_536_000)
        if isinstance(result, dict):
            signed_url = result.get("signedURL") or result.get("signed_url")
        else:
            signed_url = getattr(result, "signed_url", None) or getattr(result, "signedURL", None)
        if not signed_url:
            raise ValueError(f"Unexpected storage response: {result}")
    except Exception as exc:
        logger.error("Job photo download-url error: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to generate download URL")

    return {"url": signed_url}


@app.post("/api/jobs/photos/delete")
@limiter.limit(GENERAL_LIMIT)
async def delete_job_photo(
    request: Request,
    body: JobPhotoStoragePathRequest,
    user_id: str = Depends(get_current_user_id),
    org: dict | None = Depends(get_caller_org),
):
    """
    Remove a job photo from Supabase Storage.
    Best-effort: a storage failure is logged but never surfaced to the client —
    the attachment is deleted from the job regardless.
    """
    prefix = f"org-{org['id']}" if org else f"user-{user_id}"
    if not body.storage_path.startswith(prefix + "/job-photos/"):
        raise HTTPException(status_code=403, detail="Access denied")
    _file_path_gate(body.storage_path, user_id, org, "job-photos", "edit")

    db = get_db()
    try:
        db.storage.from_("job-photos").remove([body.storage_path])
    except Exception as exc:
        logger.error("Job photo delete error (non-fatal): %s", exc)

    return {"ok": True}


# ── Jobs ──────────────────────────────────────────────────────────────────────

def _job_with_owner(row: dict) -> dict:
    """A job as the app gets it, plus `_owner`: the account that owns the row
    for which buttons to draw: the delete route decides."""
    data = dict(row.get("data") or {})
    if row.get("user_id"):
        data["_owner"] = row["user_id"]
    else:
        data.pop("_owner", None)
    return data


@app.get("/api/jobs")
@limiter.limit(GENERAL_LIMIT)
async def list_jobs(request: Request, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org)):
    rows = _list_org_aware("jobs", user_id, org["id"] if org else None)
    return [_job_with_owner(r) for r in rows]

@app.get("/api/jobs/{job_id}")
@limiter.limit(GENERAL_LIMIT)
async def get_job(request: Request, job_id: str, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org)):
    require_safe_id(job_id, "job_id")
    return _job_with_owner(_get_one_org_aware("jobs", job_id, user_id, org["id"] if org else None))

@app.post("/api/jobs")
@limiter.limit(GENERAL_LIMIT)
async def create_job(request: Request, body: JobBody, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org)):
    _assert_can_write("jobs", user_id, org, "edit")
    data = body.model_dump()
    data.pop(_JOB_DIFF_KEY, None)   # wire-only (job_merge.py); this route stores what it is sent
    owner_id, record_org_id = _preserve_ownership("jobs", data["id"], user_id, org["id"] if org else None)
    data = _settle_record_number("jobs", data["id"], data, user_id, org["id"] if org else None)
    row = {
        "id": data["id"],
        "user_id": owner_id,
        "org_id": record_org_id,
        "job_num": data.get("jobNum"),
        "status": data.get("status", "upcoming"),
        "data": data,
    }
    saved = _upsert("jobs", row)["data"]
    return saved

@app.put("/api/jobs/{job_id}")
@limiter.limit(GENERAL_LIMIT)
async def update_job(request: Request, job_id: str, body: JobBody, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org)):
    require_safe_id(job_id, "job_id")
    _assert_can_write("jobs", user_id, org, "edit")
    data = body.model_dump()
    data.pop(_JOB_DIFF_KEY, None)   # wire-only (job_merge.py); this route stores what it is sent
    owner_id, record_org_id = _preserve_ownership("jobs", job_id, user_id, org["id"] if org else None)
    data = _settle_record_number("jobs", job_id, data, user_id, org["id"] if org else None)
    row = {
        "id": job_id,
        "user_id": owner_id,
        "org_id": record_org_id,
        "job_num": data.get("jobNum"),
        "status": data.get("status", "upcoming"),
        "data": data,
    }
    saved = _upsert("jobs", row)["data"]
    return saved

@app.delete("/api/jobs/{job_id}")
@limiter.limit(GENERAL_LIMIT)
async def delete_job(request: Request, job_id: str, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org)):
    require_safe_id(job_id, "job_id")
    db = get_db()
    _linked_gid = None
    try:
        _jr = db.table("jobs").select("data").eq("id", job_id).execute()
        _linked_gid = ((_jr.data or [{}])[0].get("data") or {}).get("linkedGroupId")
    except Exception:
        _linked_gid = None
    res = _delete_org_aware("jobs", job_id, user_id, org["id"] if org else None)
    _gone_groups: list[str] = []
    try:
        # Same scoping + paging as every other read (_list_org_aware): an
        # unpaged scan would silently miss the oldest lists past the row cap.
        for _g in _list_org_aware("project_groups", user_id, org["id"] if org else None):
            _d = _g.get("data") or {}
            if (_d.get("linkedJobId") == job_id or (_linked_gid and _g.get("id") == _linked_gid)) and _g["id"] not in _gone_groups:
                _gone_groups.append(_g["id"])
        for _gid in _gone_groups:
            db.table("project_groups").delete().eq("id", _gid).execute()
    except Exception as exc:
        logger.warning("delete_job: task-list cleanup failed for %s: %s: %s", job_id, type(exc).__name__, exc)
    if org:
        _broadcast_org_change(org["id"], "jobs", "delete", [{"id": job_id}], user_id)
        if _gone_groups:
            _broadcast_org_change(org["id"], "groups", "delete", [{"id": g} for g in _gone_groups], user_id)
    return res


# ── Quotes ────────────────────────────────────────────────────────────────────

@app.get("/api/quotes")
@limiter.limit(GENERAL_LIMIT)
async def list_quotes(request: Request, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org)):
    rows = _list_org_aware("quotes", user_id, org["id"] if org else None)
    result = []
    for r in rows:
        q = dict(r.get("data") or {})
        if r.get("public_token"):
            q["public_token"] = r["public_token"]
        result.append(q)
    return result

@app.get("/api/quotes/{quote_id}")
@limiter.limit(GENERAL_LIMIT)
async def get_quote(request: Request, quote_id: str, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org)):
    require_safe_id(quote_id, "quote_id")
    r = _get_one_org_aware("quotes", quote_id, user_id, org["id"] if org else None)
    q = dict(r.get("data") or {})
    if r.get("public_token"):
        q["public_token"] = r["public_token"]
    return q

@app.post("/api/quotes/files/upload-url")
@limiter.limit(GENERAL_LIMIT)
async def quote_file_upload_url(
    request: Request,
    body: QuoteFileUploadUrlRequest,
    user_id: str = Depends(get_current_user_id),
    org: dict | None = Depends(get_caller_org),
):
    """
    Generate a short-lived signed upload URL for a quote attachment or image.
    The frontend PUTs the blob directly to Supabase Storage.
    """
    prefix = f"org-{org['id']}" if org else f"user-{user_id}"
    _file_gate("quotes", body.quote_id, user_id, org, "edit")
    safe_name = _re.sub(r"[^\w.\-]+", "_", body.file_name or "file").lower().lstrip(".")
    safe_name = _re.sub(r"\.{2,}", ".", safe_name).lstrip(".")
    if not safe_name:
        safe_name = "file"
    storage_path = f"{prefix}/quote-files/{body.quote_id}/{body.kind}/{body.file_id}/{safe_name}"

    db = get_db()
    try:
        result = db.storage.from_("quote-files").create_signed_upload_url(storage_path)
        if isinstance(result, dict):
            upload_url = result.get("signedURL") or result.get("signed_url")
        else:
            upload_url = getattr(result, "signed_url", None) or getattr(result, "signedURL", None)
        if not upload_url:
            raise ValueError(f"Unexpected storage response: {result}")
        upload_url = _normalize_storage_url(upload_url)
    except Exception as exc:
        logger.error("Quote file upload-url error: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to generate upload URL")


    return {"upload_url": upload_url, "storage_path": storage_path}


@app.post("/api/quotes/files/download-url")
@limiter.limit(GENERAL_LIMIT)
async def quote_file_download_url(
    request: Request,
    body: QuoteFileStoragePathRequest,
    user_id: str = Depends(get_current_user_id),
    org: dict | None = Depends(get_caller_org),
):
    """
    Generate a 1-year signed download URL for a quote file.
    Called after a successful upload; the URL is stored on the attachment and
    synced via bgSync so it is available on every device.
    """
    prefix = f"org-{org['id']}" if org else f"user-{user_id}"
    if not body.storage_path.startswith(prefix + "/quote-files/"):
        raise HTTPException(status_code=403, detail="Access denied")
    _file_path_gate(body.storage_path, user_id, org, "quote-files", "view")

    db = get_db()
    try:
        result = db.storage.from_("quote-files").create_signed_url(body.storage_path, 31_536_000)
        if isinstance(result, dict):
            signed_url = result.get("signedURL") or result.get("signed_url")
        else:
            signed_url = getattr(result, "signed_url", None) or getattr(result, "signedURL", None)
        if not signed_url:
            raise ValueError(f"Unexpected storage response: {result}")
    except Exception as exc:
        logger.error("Quote file download-url error: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to generate download URL")

    return {"url": signed_url}


@app.post("/api/quotes/files/delete")
@limiter.limit(GENERAL_LIMIT)
async def delete_quote_file(
    request: Request,
    body: QuoteFileStoragePathRequest,
    user_id: str = Depends(get_current_user_id),
    org: dict | None = Depends(get_caller_org),
):
    """
    Remove a quote file from Supabase Storage.
    Best-effort: a storage failure is logged but never surfaced to the client —
    the attachment is deleted from the quote regardless.
    """
    prefix = f"org-{org['id']}" if org else f"user-{user_id}"
    if not body.storage_path.startswith(prefix + "/quote-files/"):
        raise HTTPException(status_code=403, detail="Access denied")
    _file_path_gate(body.storage_path, user_id, org, "quote-files", "edit")

    db = get_db()
    try:
        db.storage.from_("quote-files").remove([body.storage_path])
    except Exception as exc:
        logger.error("Quote file delete error (non-fatal): %s", exc)

    return {"ok": True}


@app.post("/api/requests/files/upload-url")
@limiter.limit(GENERAL_LIMIT)
async def request_file_upload_url(
    request: Request,
    body: RequestFileUploadUrlRequest,
    user_id: str = Depends(get_current_user_id),
    org: dict | None = Depends(get_caller_org),
):
    """
    Generate a short-lived signed upload URL for a request file.
    The frontend PUTs the blob directly to Supabase Storage.

    body.kind selects the sub-path — "images" (request overview photos, the
    default and the only historical value) or "notes" (note attachments). The
    MIME allowlist is kind-dependent and enforced in RequestFileUploadUrlRequest;
    one bucket serves both, so the storage layer cannot discriminate by kind.
    """
    prefix = f"org-{org['id']}" if org else f"user-{user_id}"
    _file_gate("requests", body.request_id, user_id, org, "edit")
    safe_name = _re.sub(r"[^\w.\-]+", "_", body.file_name or "file").lower().lstrip(".")
    safe_name = _re.sub(r"\.{2,}", ".", safe_name).lstrip(".")
    if not safe_name:
        safe_name = "file"
    # body.kind is allowlisted to {"images","notes"} by the model — it can never
    # inject a path segment.
    storage_path = f"{prefix}/request-files/{body.request_id}/{body.kind}/{body.file_id}/{safe_name}"

    db = get_db()
    try:
        result = db.storage.from_("request-files").create_signed_upload_url(storage_path)
        if isinstance(result, dict):
            upload_url = result.get("signedURL") or result.get("signed_url")
        else:
            upload_url = getattr(result, "signed_url", None) or getattr(result, "signedURL", None)
        if not upload_url:
            raise ValueError(f"Unexpected storage response: {result}")
        upload_url = _normalize_storage_url(upload_url)
    except Exception as exc:
        logger.error("Request file upload-url error: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to generate upload URL")


    return {"upload_url": upload_url, "storage_path": storage_path}


@app.post("/api/requests/files/download-url")
@limiter.limit(GENERAL_LIMIT)
async def request_file_download_url(
    request: Request,
    body: RequestFileStoragePathRequest,
    user_id: str = Depends(get_current_user_id),
    org: dict | None = Depends(get_caller_org),
):
    """
    Generate a 1-year signed download URL for a request overview image.
    Called after a successful upload; the URL is stored on the image entry
    and synced via bgSync so it is available on every device.
    """
    prefix = f"org-{org['id']}" if org else f"user-{user_id}"
    if not body.storage_path.startswith(prefix + "/request-files/"):
        raise HTTPException(status_code=403, detail="Access denied")
    _file_path_gate(body.storage_path, user_id, org, "request-files", "view")

    db = get_db()
    try:
        result = db.storage.from_("request-files").create_signed_url(body.storage_path, 31_536_000)
        if isinstance(result, dict):
            signed_url = result.get("signedURL") or result.get("signed_url")
        else:
            signed_url = getattr(result, "signed_url", None) or getattr(result, "signedURL", None)
        if not signed_url:
            raise ValueError(f"Unexpected storage response: {result}")
    except Exception as exc:
        logger.error("Request file download-url error: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to generate download URL")

    return {"url": signed_url}


@app.post("/api/requests/files/delete")
@limiter.limit(GENERAL_LIMIT)
async def delete_request_file(
    request: Request,
    body: RequestFileStoragePathRequest,
    user_id: str = Depends(get_current_user_id),
    org: dict | None = Depends(get_caller_org),
):
    """
    Remove a request overview image from Supabase Storage.
    Best-effort: a storage failure is logged but never surfaced to the client —
    the image entry is removed from the request regardless.
    """
    prefix = f"org-{org['id']}" if org else f"user-{user_id}"
    if not body.storage_path.startswith(prefix + "/request-files/"):
        raise HTTPException(status_code=403, detail="Access denied")
    _file_path_gate(body.storage_path, user_id, org, "request-files", "edit")

    db = get_db()
    try:
        db.storage.from_("request-files").remove([body.storage_path])
    except Exception as exc:
        logger.error("Request file delete error (non-fatal): %s", exc)

    return {"ok": True}


# ── Project Document File Storage ─────────────────────────────────────────────
# Attachments on per-job project documents (job.projectDocs[].files[]).
# Mirrors the quote-files / request-files pattern: signed upload URL → PUT blob
# → signed download URL, all bucketed by user or org prefix for isolation.
# Prerequisite: create a private bucket named "project-doc-files" in the Supabase
# Storage dashboard before these endpoints are first called.

@app.post("/api/projectdocs/files/upload-url")
@limiter.limit(GENERAL_LIMIT)
async def projectdoc_file_upload_url(
    request: Request,
    body: ProjectDocFileUploadUrlRequest,
    user_id: str = Depends(get_current_user_id),
    org: dict | None = Depends(get_caller_org),
):
    """
    Generate a short-lived signed upload URL for a project document attachment.
    The frontend PUTs the blob directly to Supabase Storage.
    """
    prefix = f"org-{org['id']}" if org else f"user-{user_id}"
    _file_gate("jobs", body.job_id, user_id, org, "edit")
    safe_name = _re.sub(r"[^\w.\-]+", "_", body.file_name or "file").lower().lstrip(".")
    safe_name = _re.sub(r"\.{2,}", ".", safe_name).lstrip(".")
    if not safe_name:
        safe_name = "file"
    storage_path = f"{prefix}/project-doc-files/{body.job_id}/{body.doc_id}/{body.file_id}/{safe_name}"

    db = get_db()
    try:
        result = db.storage.from_("project-doc-files").create_signed_upload_url(storage_path)
        if isinstance(result, dict):
            upload_url = result.get("signedURL") or result.get("signed_url")
        else:
            upload_url = getattr(result, "signed_url", None) or getattr(result, "signedURL", None)
        if not upload_url:
            raise ValueError(f"Unexpected storage response: {result}")
        upload_url = _normalize_storage_url(upload_url)
    except Exception as exc:
        if _is_storage_duplicate(exc):
            # The object is already in storage: an earlier upload of this same
            # file id landed and the client never heard back. The path is built
            # from the caller's own prefix and a per-pick id, so this can only
            # describe the caller's own earlier upload. Answer "already there"
            # so the retry can finish instead of failing forever.
            return {"exists": True, "storage_path": storage_path}
        logger.error("Project doc file upload-url error: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to generate upload URL")


    return {"upload_url": upload_url, "storage_path": storage_path}


@app.post("/api/projectdocs/files/download-url")
@limiter.limit(GENERAL_LIMIT)
async def projectdoc_file_download_url(
    request: Request,
    body: ProjectDocFileStoragePathRequest,
    user_id: str = Depends(get_current_user_id),
    org: dict | None = Depends(get_caller_org),
):
    """
    Generate a 1-year signed download URL for a project document attachment.
    """
    prefix = f"org-{org['id']}" if org else f"user-{user_id}"
    if not body.storage_path.startswith(prefix + "/project-doc-files/"):
        raise HTTPException(status_code=403, detail="Access denied")
    _file_path_gate(body.storage_path, user_id, org, "project-doc-files", "view")

    db = get_db()
    try:
        result = db.storage.from_("project-doc-files").create_signed_url(body.storage_path, 31_536_000)
        if isinstance(result, dict):
            signed_url = result.get("signedURL") or result.get("signed_url")
        else:
            signed_url = getattr(result, "signed_url", None) or getattr(result, "signedURL", None)
        if not signed_url:
            raise ValueError(f"Unexpected storage response: {result}")
    except Exception as exc:
        logger.error("Project doc file download-url error: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to generate download URL")

    return {"url": signed_url}


@app.post("/api/projectdocs/files/delete")
@limiter.limit(GENERAL_LIMIT)
async def delete_projectdoc_file(
    request: Request,
    body: ProjectDocFileStoragePathRequest,
    user_id: str = Depends(get_current_user_id),
    org: dict | None = Depends(get_caller_org),
):
    """
    Remove a project document attachment from Supabase Storage.
    Best-effort: a storage failure is logged but never surfaced to the client —
    the entry is removed from the document regardless.
    """
    prefix = f"org-{org['id']}" if org else f"user-{user_id}"
    if not body.storage_path.startswith(prefix + "/project-doc-files/"):
        raise HTTPException(status_code=403, detail="Access denied")
    _file_path_gate(body.storage_path, user_id, org, "project-doc-files", "edit")

    db = get_db()
    try:
        db.storage.from_("project-doc-files").remove([body.storage_path])
    except Exception as exc:
        logger.error("Project doc file delete error (non-fatal): %s", exc)

    return {"ok": True}


# ── Record Attachment Storage ────────────────────────────────────────────────
# Files attached to an invoice ("Internal notes"), a Project Board task, or a
# job (job form / job detail). Same shape as the project-doc-files trio and the
# same private bucket, under a /record-files/ segment of their own so neither
# trio can sign or remove the other's objects.

_RECORD_FILES_BUCKET = "project-doc-files"


def _record_file_prefix(user_id: str, org: dict | None) -> str:
    return (f"org-{org['id']}" if org else f"user-{user_id}") + "/record-files/"


@app.post("/api/attachments/files/upload-url")
@limiter.limit(GENERAL_LIMIT)
async def record_file_upload_url(
    request: Request,
    body: RecordFileUploadUrlRequest,
    user_id: str = Depends(get_current_user_id),
    org: dict | None = Depends(get_caller_org),
):
    """
    Generate a short-lived signed upload URL for a file attached to a record.
    The frontend PUTs the blob directly to Supabase Storage.
    """
    _file_gate(file_guard.table_for_kind("record-files", body.kind), body.record_id, user_id, org, "edit")
    # ASCII only: an accented name is a storage key some backends refuse, and a
    # refused key would be retried forever.
    safe_name = _re.sub(r"[^A-Za-z0-9_.\-]+", "_", body.file_name or "file").lower()
    # A name like "plan..v2.pdf" would put ".." in the path, which the
    # download and delete models refuse: the file could be stored but never
    # opened. Collapse runs of dots.
    safe_name = _re.sub(r"\.{2,}", ".", safe_name).lstrip(".")
    if not safe_name:
        safe_name = "file"
    storage_path = (
        f"{_record_file_prefix(user_id, org)}{body.kind}/{body.record_id}/{body.file_id}/{safe_name}"
    )

    db = get_db()
    try:
        result = db.storage.from_(_RECORD_FILES_BUCKET).create_signed_upload_url(storage_path)
        if isinstance(result, dict):
            upload_url = result.get("signedURL") or result.get("signed_url")
        else:
            upload_url = getattr(result, "signed_url", None) or getattr(result, "signedURL", None)
        if not upload_url:
            raise ValueError(f"Unexpected storage response: {result}")
        upload_url = _normalize_storage_url(upload_url)
    except Exception as exc:
        if _is_storage_duplicate(exc):
            # An earlier upload of this same file id landed and the client never
            # heard back. The path is the caller's own prefix plus a per-pick
            # id, so this can only be the caller's own earlier upload.
            return {"exists": True, "storage_path": storage_path}
        logger.error("Record file upload-url error: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to generate upload URL")

    return {"upload_url": upload_url, "storage_path": storage_path}


@app.post("/api/attachments/files/download-url")
@limiter.limit(GENERAL_LIMIT)
async def record_file_download_url(
    request: Request,
    body: RecordFileStoragePathRequest,
    user_id: str = Depends(get_current_user_id),
    org: dict | None = Depends(get_caller_org),
):
    """Generate a 1-year signed download URL for a record attachment."""
    if not body.storage_path.startswith(_record_file_prefix(user_id, org)):
        raise HTTPException(status_code=403, detail="Access denied")
    _file_path_gate(body.storage_path, user_id, org, "record-files", "view")

    db = get_db()
    try:
        result = db.storage.from_(_RECORD_FILES_BUCKET).create_signed_url(body.storage_path, 31_536_000)
        if isinstance(result, dict):
            signed_url = result.get("signedURL") or result.get("signed_url")
        else:
            signed_url = getattr(result, "signed_url", None) or getattr(result, "signedURL", None)
        if not signed_url:
            raise ValueError(f"Unexpected storage response: {result}")
    except Exception as exc:
        logger.error("Record file download-url error: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to generate download URL")

    return {"url": signed_url}


@app.post("/api/attachments/files/delete")
@limiter.limit(GENERAL_LIMIT)
async def delete_record_file(
    request: Request,
    body: RecordFileStoragePathRequest,
    user_id: str = Depends(get_current_user_id),
    org: dict | None = Depends(get_caller_org),
):
    """
    Remove a record attachment from Supabase Storage. Best-effort: a storage
    failure is logged, not surfaced (the entry is already off the record).
    """
    if not body.storage_path.startswith(_record_file_prefix(user_id, org)):
        raise HTTPException(status_code=403, detail="Access denied")
    _file_path_gate(body.storage_path, user_id, org, "record-files", "edit")

    db = get_db()
    try:
        db.storage.from_(_RECORD_FILES_BUCKET).remove([body.storage_path])
    except Exception as exc:
        logger.error("Record file delete error (non-fatal): %s", exc)

    return {"ok": True}


# ── Punch List File Storage ──────────────────────────────────────────────────
# Attachments on punch-list items (jobs[].data.punchItems[].attachments[]).
# Mirrors the project-doc-files trio: signed upload URL → PUT blob → signed
# download URL, all bucketed by user or org prefix for isolation.
# Prerequisite: create a private bucket named "punch-files" in the Supabase
# Storage dashboard before these endpoints are first called.

@app.post("/api/punch/files/upload-url")
@limiter.limit(GENERAL_LIMIT)
async def punch_file_upload_url(
    request: Request,
    body: PunchFileUploadUrlRequest,
    user_id: str = Depends(get_current_user_id),
    org: dict | None = Depends(get_caller_org),
):
    """Generate a short-lived signed upload URL for a punch-item attachment."""
    prefix = f"org-{org['id']}" if org else f"user-{user_id}"
    _file_gate("jobs", body.job_id, user_id, org, "edit")
    safe_name = _re.sub(r"[^\w.\-]+", "_", body.file_name or "file").lower().lstrip(".")
    safe_name = _re.sub(r"\.{2,}", ".", safe_name).lstrip(".")
    if not safe_name:
        safe_name = "file"
    storage_path = f"{prefix}/punch-files/{body.job_id}/{body.item_id}/{body.file_id}/{safe_name}"

    db = get_db()
    try:
        result = db.storage.from_("punch-files").create_signed_upload_url(storage_path)
        if isinstance(result, dict):
            upload_url = result.get("signedURL") or result.get("signed_url")
        else:
            upload_url = getattr(result, "signed_url", None) or getattr(result, "signedURL", None)
        if not upload_url:
            raise ValueError(f"Unexpected storage response: {result}")
        upload_url = _normalize_storage_url(upload_url)
    except Exception as exc:
        if _is_storage_duplicate(exc):
            # The object is already in storage: an earlier upload of this same
            # file id landed and the client never heard back. The path is built
            # from the caller's own prefix and a per-pick id, so this can only
            # describe the caller's own earlier upload. Answer "already there"
            # so the retry can finish instead of failing forever.
            return {"exists": True, "storage_path": storage_path}
        logger.error("Punch file upload-url error: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to generate upload URL")


    return {"upload_url": upload_url, "storage_path": storage_path}


@app.post("/api/punch/files/download-url")
@limiter.limit(GENERAL_LIMIT)
async def punch_file_download_url(
    request: Request,
    body: PunchFileStoragePathRequest,
    user_id: str = Depends(get_current_user_id),
    org: dict | None = Depends(get_caller_org),
):
    """Generate a 1-year signed download URL for a punch-item attachment."""
    prefix = f"org-{org['id']}" if org else f"user-{user_id}"
    if not body.storage_path.startswith(prefix + "/punch-files/"):
        raise HTTPException(status_code=403, detail="Access denied")
    _file_path_gate(body.storage_path, user_id, org, "punch-files", "view")

    db = get_db()
    try:
        result = db.storage.from_("punch-files").create_signed_url(body.storage_path, 31_536_000)
        if isinstance(result, dict):
            signed_url = result.get("signedURL") or result.get("signed_url")
        else:
            signed_url = getattr(result, "signed_url", None) or getattr(result, "signedURL", None)
        if not signed_url:
            raise ValueError(f"Unexpected storage response: {result}")
    except Exception as exc:
        logger.error("Punch file download-url error: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to generate download URL")

    return {"url": signed_url}


@app.post("/api/punch/files/delete")
@limiter.limit(GENERAL_LIMIT)
async def delete_punch_file(
    request: Request,
    body: PunchFileStoragePathRequest,
    user_id: str = Depends(get_current_user_id),
    org: dict | None = Depends(get_caller_org),
):
    """Remove a punch-item attachment from Supabase Storage. Best-effort."""
    prefix = f"org-{org['id']}" if org else f"user-{user_id}"
    if not body.storage_path.startswith(prefix + "/punch-files/"):
        raise HTTPException(status_code=403, detail="Access denied")
    _file_path_gate(body.storage_path, user_id, org, "punch-files", "edit")

    db = get_db()
    try:
        db.storage.from_("punch-files").remove([body.storage_path])
    except Exception as exc:
        logger.error("Punch file delete error (non-fatal): %s", exc)

    return {"ok": True}


@app.post("/api/quotes")
@limiter.limit(GENERAL_LIMIT)
async def create_quote(request: Request, body: QuoteBody, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org)):
    _assert_can_write("quotes", user_id, org, "edit")
    import os as _os
    data = body.model_dump()
    owner_id, record_org_id = _preserve_ownership("quotes", data["id"], user_id, org["id"] if org else None)
    data = _settle_record_number("quotes", data["id"], data, user_id, org["id"] if org else None)
    _held = get_db().table("quotes").select("public_token").eq("id", data["id"]).execute()
    public_token = (_held.data[0].get("public_token") if _held.data else None) or _os.urandom(32).hex()
    row = {
        "id":           data["id"],
        "user_id":      owner_id,
        "org_id":       record_org_id,
        "quote_num":    data.get("quoteNum"),
        "status":       data.get("status", "draft"),
        "public_token": public_token,
        "data":         data,
    }
    saved = _upsert("quotes", row)
    result = dict(saved.get("data") or {})
    result["public_token"] = saved.get("public_token") or public_token
    return result

@app.put("/api/quotes/{quote_id}")
@limiter.limit(GENERAL_LIMIT)
async def update_quote(request: Request, quote_id: str, body: QuoteBody, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org)):
    require_safe_id(quote_id, "quote_id")
    _assert_can_write("quotes", user_id, org, "edit")
    data = body.model_dump()
    owner_id, record_org_id = _preserve_ownership("quotes", quote_id, user_id, org["id"] if org else None)

    # Preserve public_token and backend-written tracking fields that the frontend
    # may not have in its local state (e.g. firstViewedAt set by /view endpoint,
    # acceptedBy/signatureImage set by /accept, changesRequested* set by /request-changes).
    db = get_db()
    existing = db.table("quotes").select("public_token, data").eq("id", quote_id).execute()
    existing_token = existing.data[0]["public_token"] if existing.data else None
    existing_data  = existing.data[0].get("data") or {} if existing.data else {}

    _BACKEND_ONLY_FIELDS = (
        "firstViewedAt",
        "acceptedBy", "acceptedAt", "acceptedIp", "signatureImage",
        "changesRequestedBy", "changesRequestedAt", "changesRequestedNote",
    )
    for field in _BACKEND_ONLY_FIELDS:
        if existing_data.get(field) and not data.get(field):
            data[field] = existing_data[field]
    data = _settle_record_number("quotes", quote_id, data, user_id, org["id"] if org else None)

    row = {
        "id":        quote_id,
        "user_id":   owner_id,
        "org_id":    record_org_id,
        "quote_num": data.get("quoteNum"),
        "status":    data.get("status", "draft"),
        "data":      data,
    }
    if existing_token:
        row["public_token"] = existing_token

    saved = _upsert("quotes", row)
    result = dict(saved.get("data") or {})
    token = saved.get("public_token") or existing_token
    if token:
        result["public_token"] = token
    return result

@app.delete("/api/quotes/{quote_id}")
@limiter.limit(GENERAL_LIMIT)
async def delete_quote(request: Request, quote_id: str, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org)):
    require_safe_id(quote_id, "quote_id")
    res = _delete_org_aware("quotes", quote_id, user_id, org["id"] if org else None)
    if org:
        _broadcast_org_change(org["id"], "quotes", "delete", [{"id": quote_id}], user_id)
    return res


@app.post("/api/quotes/{quote_id}/reset-view-tracking")
@limiter.limit(GENERAL_LIMIT)
async def reset_quote_view_tracking(request: Request, quote_id: str, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org)):
    """
    Clear firstViewedAt on a quote so the next public open re-fires the
    contractor notification. Lets users re-test the open-tracking flow
    and lets them reset when they sent a fresh copy to a new recipient.
    """
    require_safe_id(quote_id, "quote_id")
    db = get_db()

    # Scope lookup by owner OR org so org members can reset shared quotes.
    query = db.table("quotes").select("id, user_id, org_id, data").eq("id", quote_id)
    res = query.execute()
    if not res.data:
        raise HTTPException(status_code=404, detail="Quote not found")

    row = res.data[0]
    caller_org_id = org["id"] if org else None
    if row["user_id"] != user_id and (not caller_org_id or row.get("org_id") != caller_org_id):
        raise HTTPException(status_code=404, detail="Quote not found")

    data = row.get("data") or {}
    data.pop("firstViewedAt", None)
    db.table("quotes").update({"data": data}).eq("id", quote_id).execute()
    logger.info("reset_quote_view_tracking | quote=%s | user=%s", quote_id, user_id)
    return {"reset": True}


# ── Clients ───────────────────────────────────────────────────────────────────

@app.get("/api/clients")
@limiter.limit(GENERAL_LIMIT)
async def list_clients(request: Request, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org)):
    rows = _list_org_aware("clients", user_id, org["id"] if org else None)
    return [r["data"] for r in rows]

@app.post("/api/clients")
@limiter.limit(GENERAL_LIMIT)
async def save_client(request: Request, body: ClientBody, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org)):
    _assert_can_write("clients", user_id, org, "edit")
    data = body.model_dump()
    owner_id, record_org_id = _preserve_ownership("clients", data["id"], user_id, org["id"] if org else None)
    row = {"id": data["id"], "user_id": owner_id, "org_id": record_org_id, "data": data}
    return _upsert("clients", row)["data"]

@app.put("/api/clients/{client_id}")
@limiter.limit(GENERAL_LIMIT)
async def update_client(request: Request, client_id: str, body: ClientBody, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org)):
    require_safe_id(client_id, "client_id")
    _assert_can_write("clients", user_id, org, "edit")
    data = body.model_dump()
    owner_id, record_org_id = _preserve_ownership("clients", client_id, user_id, org["id"] if org else None)
    row = {"id": client_id, "user_id": owner_id, "org_id": record_org_id, "data": data}
    return _upsert("clients", row)["data"]

@app.delete("/api/clients/{client_id}")
@limiter.limit(GENERAL_LIMIT)
async def delete_client(request: Request, client_id: str, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org), perms: dict = Depends(get_caller_permissions)):
    require_safe_id(client_id, "client_id")
    res = _delete_org_aware("clients", client_id, user_id, org["id"] if org else None, permissions=perms)
    if org:
        _broadcast_org_change(org["id"], "clients", "delete", [{"id": client_id}], user_id)
    return res


_CREW_PRO_PLANS = ["pro", "business"]
_CREW_PAYROLL_SUBTYPES = frozenset({"payroll_config", "payroll_period"})
_CREW_PAYROLL_ID_PREFIXES = ("CRWCFG-", "CRWPAY-")
_CREW_PAYROLL_EDIT_ROLES = frozenset({"owner", "ops"})   # legacy 'admin' resolves to 'ops'
_CREW_KIND_DOMAIN = {"crew": "crew_management", "sub": "subcontractors", "payroll": "crew_management"}
# Realtime entity for payroll docs. A tab still running an older dashboard
# ignores an entity it doesn't know (its _cfg() returns null) but would put a
# payroll doc broadcast on 'crew' into CREW as a nameless crew member.
_CREW_PAYROLL_ENTITY = "crew_payroll"


def _crew_kind(data) -> str:
    st = data.get("subType") if isinstance(data, dict) else None
    if st == "subcontractor":
        return "sub"
    if isinstance(st, str) and st in _CREW_PAYROLL_SUBTYPES:
        return "payroll"
    return "crew"


def _crew_row_kinds(record_id, *datas) -> set:
    """Every kind a crew row is, judged from each given data dict (incoming
    and/or stored; None = no such copy) plus the id's payroll prefix."""
    kinds = {_crew_kind(d) for d in datas if d is not None}
    if str(record_id or "").startswith(_CREW_PAYROLL_ID_PREFIXES):
        kinds.add("payroll")
    return kinds or {"crew"}


def _crew_payroll_id_is_callers(record_id: str, user_id: str, org: dict | None) -> bool:
    """A NEW row with a payroll-prefixed id must carry the caller's own scope
    (their org id or their user id). Ids are a global TEXT primary key: without
    this anyone could pre-create another company's CRWCFG-<their org id>, and the
    """
    rid = str(record_id or "")
    if not rid.startswith(_CREW_PAYROLL_ID_PREFIXES):
        return True
    for scope in (org.get("id") if org else None, user_id):
        if scope and (rid == f"CRWCFG-{scope}" or rid.startswith(f"CRWPAY-{scope}-")):
            return True
    return False


def _crew_broadcast_entity(record_id, data) -> str:
    return _CREW_PAYROLL_ENTITY if "payroll" in _crew_row_kinds(record_id, data) else "crew"


def _crew_sees_wages(user_id: str, org: dict | None, role: str | None = None) -> bool:
    """Pay rates, pay adjustments, payroll ids and approved weeks' frozen pay are
    crwCanSeeWages. Org-less accounts and the org owner always see them."""
    if not org or org.get("owner_user_id") == user_id:
        return True
    return (role or _resolve_caller_role(user_id, org)) in _CREW_PAYROLL_EDIT_ROLES


def _crew_approved_weeks(user_id: str, org: dict | None, weeks: set, cache: dict) -> set:
    """Which of `weeks` the company has approved (payroll_period CRWPAY-<scope>-<week>
    with status 'approved'). `cache` is per request: one lookup per week."""
    scope = org["id"] if org else user_id
    prefix = f"CRWPAY-{scope}-"
    todo = [w for w in weeks if w not in cache]
    if todo:
        try:
            rows = get_db().table("crew").select("id, data").in_("id", [prefix + w for w in todo]).execute().data or []
        except Exception as exc:
            # Fail open: the dashboard locks approved weeks too; refusing the
            # whole save because the lookup hiccuped would lose real hours.
            logger.warning("crew approved-week lookup failed: %s: %s", type(exc).__name__, exc)
            rows = []
        approved = {str(r.get("id"))[len(prefix):] for r in rows
                    if str(r.get("id") or "").startswith(prefix) and (r.get("data") or {}).get("status") == "approved"}
        for w in todo:
            cache[w] = w in approved
    return {w for w in weeks if cache.get(w)}


class _CrewAccess:
    """What one caller may do with each kind of crew row. Build once per request."""

    def __init__(self, user_id: str, org: dict | None, perms: dict | None = None):
        self.user_id = user_id
        self.org = org
        self.full = (not org) or org.get("owner_user_id") == user_id
        self.plan_denial: str | None = None
        if org:
            try:
                require_org_plan(org, _CREW_PRO_PLANS)
            except HTTPException as exc:
                self.plan_denial = str(exc.detail)
        self._perms = perms
        self._role: str | None = None

    def _has(self, domain: str, action: str) -> bool:
        if self._perms is None:
            self._perms = _member_permissions(self.user_id, self.org)
        return bool(self._perms.get(domain, {}).get(action, False))

    def plan_allows(self, kinds) -> bool:
        return self.plan_denial is None or set(kinds) <= {"sub"}

    def can_view(self, kind: str) -> bool:
        return self.full or self._has(_CREW_KIND_DOMAIN[kind], "view")

    def edit_refusal(self, kind: str) -> str | None:
        if self.full:
            return None
        domain = _CREW_KIND_DOMAIN[kind]
        if not self._has(domain, "edit"):
            return f"You don't have permission to edit {domain.replace('_', ' ')}"
        if kind == "payroll":
            if self._role is None:
                self._role = _resolve_caller_role(self.user_id, self.org)
            if self._role not in _CREW_PAYROLL_EDIT_ROLES:
                return "Only the owner or an Ops Manager can approve payroll or change the overtime rule"
        return None

    def kinds_refusal(self, kinds) -> tuple[int, str] | None:
        """(status, reason) refusing a write/delete touching these kinds, or None."""
        if not self.plan_allows(kinds):
            return 402, self.plan_denial
        for kind in sorted(kinds):
            reason = self.edit_refusal(kind)
            if reason:
                return 403, reason
        return None

    def write_refusal(self, record_id: str, incoming: dict, stored: dict | None) -> tuple[int, str] | None:
        """`stored` = the existing row's data, or None when the row is new."""
        if stored is None and not _crew_payroll_id_is_callers(record_id, self.user_id, self.org):
            return 403, "This payroll record id belongs to another account"
        return self.kinds_refusal(_crew_row_kinds(record_id, incoming, stored))

    def sees_wages(self) -> bool:
        if self.full:
            return True
        if self._role is None:
            self._role = _resolve_caller_role(self.user_id, self.org)
        return _crew_sees_wages(self.user_id, self.org, self._role)

    def prepare_record(self, incoming: dict, stored: dict | None, approved_cache: dict) -> dict:
        """The record to store for an accepted write (crew_merge.py): crew members
        are merged field by field with the stored copy — hours per cell, approved
        weeks frozen, wages kept from the stored copy for a caller who may not see
        them; an approved week saved back from a redacted copy keeps its frozen pay."""
        if is_crew_member(incoming) and (stored is None or is_crew_member(stored)):
            locked = _crew_approved_weeks(self.user_id, self.org, touched_weeks(incoming, stored), approved_cache)
            return merge_crew_member(incoming, stored, can_see_wages=self.sees_wages(), locked_weeks=locked)
        if incoming.get("subType") == "payroll_period":
            return keep_frozen_pay(incoming, stored)
        out = dict(incoming)
        out.pop(_CREW_REDACTED_FLAG, None)
        return out

    def readable(self, data):
        """`data` as this caller may read it."""
        return data if self.sees_wages() else redact_crew_data(data)

    def row_visible(self, row: dict, include_payroll: bool) -> bool:
        kinds = _crew_row_kinds(row.get("id"), row.get("data"))
        if "payroll" in kinds and not include_payroll:
            return False   # old dashboards would render a payroll doc as a crew member
        if not self.plan_allows(kinds):
            return False   # starter/free/lapsed org: subcontractors only
        if row.get("user_id") == self.user_id:
            return True    # own rows: always (existing semantics)
        return all(self.can_view(k) for k in kinds)


class _CrewRowPolicy:
    """`row_policy` for _simple_router("crew") — see the block comment above."""

    def list_rows(self, table: str, user_id: str, org: dict | None, perms: dict, include: set,
                  ignore_plan: bool = False) -> list:
        access = _CrewAccess(user_id, org, perms)
        if ignore_plan:
            access.plan_denial = None
        include_payroll = "payroll" in include
        org_id = org["id"] if org else None
        if org_id and not (access.can_view("sub") or access.can_view("crew")):
            org_id = None  # can't see any teammate row: skip the shared fetch
        rows = _list_org_aware(table, user_id, org_id, permissions=perms,
                               shared_visible=lambda r: access.row_visible(r, include_payroll))
        rows = [r for r in rows if r.get("user_id") != user_id or access.row_visible(r, include_payroll)]
        if access.sees_wages():
            return rows
        return [dict(r, data=redact_crew_data(r.get("data"))) for r in rows]

    def prepare_write(self, table: str, record: dict, user_id: str, org: dict | None, perms: dict) -> dict:
        """Refuse (raises) or return the record to store — merged with the stored copy."""
        res = get_db().table(table).select("id, data").eq("id", record["id"]).execute()
        stored = ((res.data[0].get("data") or {}) if res.data else None)
        access = _CrewAccess(user_id, org, perms)
        refusal = access.write_refusal(record["id"], record, stored)
        if refusal:
            raise HTTPException(status_code=refusal[0], detail=refusal[1])
        return access.prepare_record(record, stored, {})

    def response_record(self, data: dict, user_id: str, org: dict | None, perms: dict) -> dict:
        return _CrewAccess(user_id, org, perms).readable(data)

    def broadcast_record(self, data: dict) -> dict:
        # One realtime channel per org reaches every member, whatever their role,
        # so wages never ride a broadcast: wage viewers keep their local pay
        # fields and refetch (the dashboard's crwPrepareIncoming).
        return redact_crew_data(data)

    def check_delete(self, row: dict, user_id: str, org: dict | None, perms: dict) -> None:
        # Decided by the STORED row's kind. Unlike the generic delete, an org
        # member needs edit on the kind's domain even for a row they created.
        refusal = _CrewAccess(user_id, org, perms).kinds_refusal(_crew_row_kinds(row.get("id"), row.get("data") or {}))
        if refusal:
            raise HTTPException(status_code=refusal[0], detail=refusal[1])

    def broadcast_entity(self, table: str, record_id, data) -> str:
        return _crew_broadcast_entity(record_id, data)


_CREW_ROW_POLICY = _CrewRowPolicy()


# ── Simple entity routes (estimates, expenses, crew, materials, docs, punch lists)
# All follow the same pattern: list / upsert / delete

def _named(name: str):
    """Give a generated route handler its own __name__ BEFORE @limiter.limit sees
    it. slowapi registers limits under `module.__name__`; while the 11 tables'
    handlers were all called `_list_entity` (etc.), every table's request ran
    all 11 "120/minute" limits against its URL's counter — 11 hits per call, so
    about 10 calls a minute per table per user instead of 120."""
    def deco(fn):
        fn.__name__ = fn.__qualname__ = name
        return fn
    return deco


_UNBROADCAST_TABLES: frozenset = frozenset()


def _stored_data(table: str, record_id: str) -> dict | None:
    """The stored `data` of one row, or None when the row does not exist yet."""
    res = get_db().table(table).select("data").eq("id", record_id).execute()
    return (res.data[0].get("data") or {}) if res.data else None


def _simple_router(table: str, requires_plan: list[str] | None = None, row_policy=None, data_view=None,
                   data_merge=None, write_action: str = "edit", gate_deletes: bool = False, append_only: bool = False,
                   delete_refusal=None, answer_view=None):
    """
    Register list / upsert / delete for a simple entity.
    If requires_plan is provided, routes enforce org plan gating:
      - no org → graceful pass-through (existing solo users unaffected)
      - org with wrong plan or inactive subscription → HTTP 402
    Gated routes are also org-aware: list returns own + org rows;
    upsert stamps org_id; delete allows org members to delete org rows.


    row_policy, when given, is for a table whose rows are several kinds with
    different plan + permission rules (crew — _CrewRowPolicy). It REPLACES
    requires_plan and the table-level domain checks on all three routes:
      list_rows(table, user_id, org, perms, include:set) -> rows
      prepare_write(table, record, user_id, org, perms)  -> record to store; raises to refuse
      response_record(data, user_id, org, perms)         -> what the writer gets back
      check_delete(stored_row, user_id, org, perms)      raises to refuse
      broadcast_entity(table, record_id, data) -> realtime entity name
      broadcast_record(data)                   -> what teammates receive
    Tenant isolation (_list_org_aware / _preserve_ownership /
    _delete_org_aware) is unchanged underneath it.
    """

    if row_policy is not None:
        @app.get(f"/api/{table}")
        @limiter.limit(GENERAL_LIMIT)
        @_named(f"simple_list_{table}")
        async def _list_entity(request: Request, include: str = "", user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org), perms: dict = Depends(get_caller_permissions)):
            wanted = {s.strip() for s in (include or "").split(",") if s.strip()}
            rows = row_policy.list_rows(table, user_id, org, perms, wanted)
            return [r["data"] for r in rows]

        @app.post(f"/api/{table}")
        @limiter.limit(GENERAL_LIMIT)
        @_named(f"simple_upsert_{table}")
        async def _upsert_entity(request: Request, body: SimpleEntityBody, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org), perms: dict = Depends(get_caller_permissions)):
            data = body.model_dump()
            owner_id, record_org_id = _preserve_ownership(table, data["id"], user_id, org["id"] if org else None)
            data = row_policy.prepare_write(table, data, user_id, org, perms)
            row = {"id": data["id"], "user_id": owner_id, "org_id": record_org_id, "data": data}
            saved = _upsert(table, row)["data"]
            if org:
                _broadcast_org_change(org["id"], row_policy.broadcast_entity(table, data["id"], data), "upsert",
                                      [row_policy.broadcast_record(saved)], user_id)
            return row_policy.response_record(saved, user_id, org, perms)

        @app.delete(f"/api/{table}/{{item_id}}")
        @limiter.limit(GENERAL_LIMIT)
        @_named(f"simple_delete_{table}")
        async def _delete_entity(request: Request, item_id: str, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org), perms: dict = Depends(get_caller_permissions)):
            require_safe_id(item_id, "item_id")
            seen: dict = {"row": {}}

            def _check(row: dict) -> None:
                seen["row"] = row
                row_policy.check_delete(row, user_id, org, perms)

            res = _delete_org_aware(table, item_id, user_id, org["id"] if org else None, permissions=perms, row_check=_check)
            if org:
                _broadcast_org_change(org["id"], row_policy.broadcast_entity(table, item_id, seen["row"].get("data")), "delete", [{"id": item_id}], user_id)
            return res

    elif requires_plan:
        @app.get(f"/api/{table}")
        @limiter.limit(GENERAL_LIMIT)
        @_named(f"simple_list_{table}")
        async def _list_entity(request: Request, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org), perms: dict = Depends(get_caller_permissions)):
            require_org_plan(org, requires_plan)
            rows = _list_org_aware(table, user_id, org["id"] if org else None, permissions=perms)
            if data_view is not None:
                return [data_view(r["data"], user_id, org) for r in rows]
            return [r["data"] for r in rows]

        @app.post(f"/api/{table}")
        @limiter.limit(GENERAL_LIMIT)
        @_named(f"simple_upsert_{table}")
        async def _upsert_entity(request: Request, body: SimpleEntityBody, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org)):
            require_org_plan(org, requires_plan)
            _assert_can_write(table, user_id, org, write_action)
            data = body.model_dump()
            owner_id, record_org_id = _preserve_ownership(table, data["id"], user_id, org["id"] if org else None)
            if append_only and owner_id != user_id:
                raise HTTPException(status_code=403, detail="Only the person who recorded this can change it")
            sent = data
            if data_merge is not None:
                data = data_merge(data, _stored_data(table, data["id"]), user_id, org)
            row = {"id": data["id"], "user_id": owner_id, "org_id": record_org_id, "data": data}
            saved = _upsert(table, row)["data"]
            tell = bool(org)
            if answer_view is not None:
                saved, tell = answer_view(saved, sent, user_id, org, owner_id, record_org_id)
            if tell and table not in _UNBROADCAST_TABLES:
                _broadcast_org_change(org["id"], table, "upsert", [row["data"]], user_id)
            return data_view(saved, user_id, org) if data_view is not None else saved

        @app.delete(f"/api/{table}/{{item_id}}")
        @limiter.limit(GENERAL_LIMIT)
        @_named(f"simple_delete_{table}")
        async def _delete_entity(request: Request, item_id: str, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org), perms: dict = Depends(get_caller_permissions)):
            require_org_plan(org, requires_plan)
            require_safe_id(item_id, "item_id")
            # A delete needs the write permission for these tables even on your own row
            # (a view-only member could otherwise erase a vendor's decision history).
            if write_action != "edit" or gate_deletes:
                _assert_can_write(table, user_id, org, write_action)
            if delete_refusal is not None:
                # Read through the same visibility check as a GET, so a refusal never
                # describes a row the caller can't see.
                _stored = _get_one_org_aware(table, item_id, user_id, org["id"] if org else None, permissions=perms)
                _why = delete_refusal(_stored.get("data") or {})
                if _why:
                    raise HTTPException(status_code=409, detail=_why)
            res = _delete_org_aware(table, item_id, user_id, org["id"] if org else None, permissions=perms)
            if org and table not in _UNBROADCAST_TABLES:
                _broadcast_org_change(org["id"], table, "delete", [{"id": item_id}], user_id)
            return res

    else:
        @app.get(f"/api/{table}")
        @limiter.limit(GENERAL_LIMIT)
        @_named(f"simple_list_{table}")
        async def _list_entity(request: Request, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org), perms: dict = Depends(get_caller_permissions)):
            rows = _list_org_aware(table, user_id, org["id"] if org else None, permissions=perms)
            return [r["data"] for r in rows]

        @app.post(f"/api/{table}")
        @limiter.limit(GENERAL_LIMIT)
        @_named(f"simple_upsert_{table}")
        async def _upsert_entity(request: Request, body: SimpleEntityBody, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org)):
            _assert_can_write(table, user_id, org, "edit")
            data = body.model_dump()
            owner_id, record_org_id = _preserve_ownership(table, data["id"], user_id, org["id"] if org else None)
            row = {"id": data["id"], "user_id": owner_id, "org_id": record_org_id, "data": data}
            saved = _upsert(table, row)["data"]
            if org:
                _broadcast_org_change(org["id"], table, "upsert", [saved], user_id)
            return saved

        @app.delete(f"/api/{table}/{{item_id}}")
        @limiter.limit(GENERAL_LIMIT)
        @_named(f"simple_delete_{table}")
        async def _delete_entity(request: Request, item_id: str, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org), perms: dict = Depends(get_caller_permissions)):
            require_safe_id(item_id, "item_id")
            res = _delete_org_aware(table, item_id, user_id, org["id"] if org else None, permissions=perms)
            if org:
                _broadcast_org_change(org["id"], table, "delete", [{"id": item_id}], user_id)
            return res

    return _list_entity, _upsert_entity, _delete_entity

_simple_router("estimates")
_simple_router("estimate_templates")

# ── Expense Receipt Storage ────────────────────────────────────────────────────
# Prerequisite: create a private bucket named "expense-receipts" in the Supabase
# Storage dashboard before these endpoints are first called.
# These routes MUST be registered BEFORE _simple_router("expenses") so FastAPI
# resolves /api/expenses/receipts/... before /api/expenses/{item_id}.

@app.post("/api/expenses/receipts/upload-url")
@limiter.limit(GENERAL_LIMIT)
async def expense_receipt_upload_url(
    request: Request,
    body: ExpenseReceiptUploadUrlRequest,
    user_id: str = Depends(get_current_user_id),
    org: dict | None = Depends(get_caller_org),
):
    """
    Generate a short-lived signed upload URL for an expense receipt.
    The frontend PUTs the file directly to Supabase Storage.
    Supports images (JPEG/PNG/WebP) and PDFs.
    """
    prefix = f"org-{org['id']}" if org else f"user-{user_id}"
    _file_gate("expenses", body.expense_id, user_id, org, "edit")
    safe_name = _re.sub(r"[^\w.\-]+", "_", body.file_name or "receipt.jpg").lower().lstrip(".")
    safe_name = _re.sub(r"\.{2,}", ".", safe_name).lstrip(".")
    if "." not in safe_name:
        safe_name += ".bin"
    # Multi-file per expense: path includes file_id so distinct attachments don't
    # collide. Legacy single-receipt callers omit file_id — the older path shape
    # is preserved so already-stored files remain reachable.
    if body.file_id:
        storage_path = f"{prefix}/expense-receipts/{body.expense_id}/{body.file_id}/{safe_name}"
    else:
        storage_path = f"{prefix}/expense-receipts/{body.expense_id}/{safe_name}"

    db = get_db()
    try:
        # Replace-on-duplicate so the legacy single-receipt path (no file_id in
        # the URL) doesn't 400 on a re-upload of the same file name. Multi-file
        # callers go through the file_id branch above and never collide.
        result = _create_signed_upload_url_replacing(db, "expense-receipts", storage_path)
        if isinstance(result, dict):
            upload_url = result.get("signedURL") or result.get("signed_url")
        else:
            upload_url = getattr(result, "signed_url", None) or getattr(result, "signedURL", None)
        if not upload_url:
            raise ValueError(f"Unexpected storage response: {result}")
        upload_url = _normalize_storage_url(upload_url)
    except Exception as exc:
        logger.error("Expense receipt upload-url error: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to generate upload URL")

    return {"upload_url": upload_url, "storage_path": storage_path}


@app.post("/api/expenses/receipts/download-url")
@limiter.limit(GENERAL_LIMIT)
async def expense_receipt_download_url(
    request: Request,
    body: ExpenseReceiptStoragePathRequest,
    user_id: str = Depends(get_current_user_id),
    org: dict | None = Depends(get_caller_org),
):
    """
    Generate a 1-year signed download URL for an expense receipt.
    Called after a successful upload; the URL is stored on the expense and
    synced via bgSync so it is available on every device.
    """
    prefix = f"org-{org['id']}" if org else f"user-{user_id}"
    if not body.storage_path.startswith(prefix + "/expense-receipts/"):
        raise HTTPException(status_code=403, detail="Access denied")
    _file_path_gate(body.storage_path, user_id, org, "expense-receipts", "view")

    db = get_db()
    try:
        result = db.storage.from_("expense-receipts").create_signed_url(body.storage_path, 31_536_000)
        if isinstance(result, dict):
            signed_url = result.get("signedURL") or result.get("signed_url")
        else:
            signed_url = getattr(result, "signed_url", None) or getattr(result, "signedURL", None)
        if not signed_url:
            raise ValueError(f"Unexpected storage response: {result}")
    except Exception as exc:
        logger.error("Expense receipt download-url error: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to generate download URL")

    return {"url": signed_url}


@app.post("/api/expenses/receipts/delete")
@limiter.limit(GENERAL_LIMIT)
async def delete_expense_receipt(
    request: Request,
    body: ExpenseReceiptStoragePathRequest,
    user_id: str = Depends(get_current_user_id),
    org: dict | None = Depends(get_caller_org),
):
    """
    Remove an expense receipt from Supabase Storage.
    Best-effort: a storage failure is logged but never surfaced to the client.
    """
    prefix = f"org-{org['id']}" if org else f"user-{user_id}"
    if not body.storage_path.startswith(prefix + "/expense-receipts/"):
        raise HTTPException(status_code=403, detail="Access denied")
    _file_path_gate(body.storage_path, user_id, org, "expense-receipts", "edit")

    db = get_db()
    try:
        db.storage.from_("expense-receipts").remove([body.storage_path])
    except Exception as exc:
        logger.error("Expense receipt delete error (non-fatal): %s", exc)

    return {"ok": True}


_simple_router("expenses")
# Per-row policy, not a table plan gate: crew members + payroll docs are
# pro/business, subcontractors are every plan (see _CrewRowPolicy).
_simple_router("crew",        row_policy=_CREW_ROW_POLICY)
_simple_router("materials")


def _doc_file_write_check(table: str, doc_id: str, user_id: str, org: dict | None) -> None:
    """
    domain's edit permission. An existing row must be the caller's own or in their org
    (404 otherwise). Re-uploading a name replaces the stored file, so on a teammate's
    Business Documents row it needs what deleting that file needs: business_docs.delete."""
    _assert_can_write(table, user_id, org, "edit")
    try:
        rows = get_db().table(table).select("user_id, org_id").eq("id", doc_id).execute().data or []
    except Exception as exc:
        logger.error("%s upload-url ownership lookup failed: %s: %s", table, type(exc).__name__, exc)
        raise HTTPException(status_code=503, detail="Could not verify this document — please try again")
    if not rows or rows[0].get("user_id") == user_id:
        return
    if not (org and rows[0].get("org_id") == org["id"]):
        raise HTTPException(status_code=404, detail="Document not found")
    if table == "business_documents" and not _can_access(user_id, org, "business_docs", "delete"):
        raise HTTPException(status_code=403, detail="You don't have permission to replace a teammate's business document")


def _own_file_ref_ok(row: dict, bucket: Any, path: Any, expected_bucket: str, folder: str) -> bool:
    """A Documents or Business Documents row may only sign or remove its OWN file:
    """
    if (bucket or expected_bucket) != expected_bucket or not isinstance(path, str) or not path or "\\" in path:
        return False
    parts = path.split("/")
    if len(parts) != 4 or any(seg in ("", ".", "..") for seg in parts):
        return False
    owners = set()
    if row.get("user_id"):
        owners.add(f"user-{row.get('user_id')}")
    if row.get("org_id"):
        owners.add(f"org-{row.get('org_id')}")
    return parts[0] in owners and parts[1] == folder and parts[2] == str(row.get("id"))


# ── Business Documents: file upload/download routes ───────────────────────────
# Org-wide internal document library (processes, SDs, SOPs, policies). No plan
# gate (all plans, like finance_records). Files live in the private
# `business-documents` bucket; allowed types are PDF/MD/CSV/XLS/XLSX/DOC/DOCX,
# enforced at the UI, this validator, and the bucket's allowed_mime_types.
# These three routes are registered BEFORE _simple_router("business_documents")
# so /upload-url and /{doc_id}/file* match ahead of the generic CRUD routes.
_BIZDOC_MIME_EXT = {
    "application/pdf": ".pdf",
    "text/markdown": ".md",
    "text/csv": ".csv",
    "application/vnd.ms-excel": ".xls",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/msword": ".doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
}


@app.post("/api/business_documents/upload-url")
@limiter.limit(GENERAL_LIMIT)
async def business_doc_upload_url(
    request: Request,
    body: BusinessDocUploadUrlRequest,
    user_id: str = Depends(get_current_user_id),
    org: dict | None = Depends(get_caller_org),
):
    """
    Generate a short-lived signed upload URL for a Business Documents file.
    The doc does NOT need to exist in the DB yet — path is deterministic from doc_id.
    The frontend uploads directly to Supabase Storage (backend never handles the binary).
    After upload completes, the frontend writes file metadata via bgSync.
    """
    _doc_file_write_check("business_documents", body.doc_id, user_id, org)
    safe_name = _re.sub(r"[^\w.\-]+", "_", body.file_name).lower().lstrip(".")
    if not safe_name:
        safe_name = "file"
    if "." not in safe_name:
        safe_name += _BIZDOC_MIME_EXT.get(body.mime_type, "")

    prefix = f"org-{org['id']}" if org else f"user-{user_id}"
    storage_path = f"{prefix}/business-documents/{body.doc_id}/{safe_name}"

    db = get_db()
    try:
        # Replace-on-duplicate: re-uploading the same file name to the same
        # doc deletes the prior object first instead of returning 400 Duplicate.
        result = _create_signed_upload_url_replacing(db, "business-documents", storage_path)
        if isinstance(result, dict):
            signed_url = result.get("signedURL") or result.get("signed_url")
        else:
            signed_url = getattr(result, "signed_url", None) or getattr(result, "signedURL", None)
        if not signed_url:
            raise ValueError(f"Unexpected storage response: {result}")
        signed_url = _normalize_storage_url(signed_url)
    except Exception as exc:
        logger.error("Business documents storage signed upload URL error: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to generate upload URL")

    return {"signed_url": signed_url, "storage_path": storage_path}


@app.get("/api/business_documents/{doc_id}/file-url")
@limiter.limit(GENERAL_LIMIT)
async def business_doc_file_url(
    request: Request,
    doc_id: str,
    user_id: str = Depends(get_current_user_id),
    org: dict | None = Depends(get_caller_org),
):
    """Generate a 60-minute signed download URL for a business document's file (org-aware view gate)."""
    require_safe_id(doc_id, "doc_id")
    db = get_db()
    row = _get_one_org_aware("business_documents", doc_id, user_id, org["id"] if org else None)
    rdata = row.get("data") or {}
    storage_path   = rdata.get("storage_path")
    storage_bucket = rdata.get("storage_bucket") or "business-documents"
    has_file       = bool(rdata.get("has_file"))
    if not has_file or not storage_path:
        raise HTTPException(status_code=404, detail="No file attached to this document")
    if not _own_file_ref_ok(row, storage_bucket, storage_path, "business-documents", "business-documents"):
        logger.warning("business_documents file-url refused a foreign storage ref on doc %s", doc_id)
        raise HTTPException(status_code=404, detail="No file attached to this document")
    try:
        result = db.storage.from_(storage_bucket).create_signed_url(storage_path, 3600)
        if isinstance(result, dict):
            signed_url = result.get("signedURL") or result.get("signed_url")
        else:
            signed_url = getattr(result, "signed_url", None) or getattr(result, "signedURL", None)
        if not signed_url:
            raise ValueError(f"Unexpected storage response: {result}")
    except Exception as exc:
        logger.error("Business documents storage signed URL error: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to generate file URL")
    return {"signed_url": signed_url}


@app.delete("/api/business_documents/{doc_id}/file")
@limiter.limit(GENERAL_LIMIT)
async def business_doc_delete_file(
    request: Request,
    doc_id: str,
    user_id: str = Depends(get_current_user_id),
    org: dict | None = Depends(get_caller_org),
):
    """
    Remove the attached file from Storage and clear file metadata on the row.
    Delete is restricted to the uploader (owns the row) or a caller with the
    business_docs.delete permission (org owner + admin/ops) — the accidental-
    deletion safeguard. Members without that permission can only delete their own.
    """
    require_safe_id(doc_id, "doc_id")
    db = get_db()
    row = _get_one_org_aware("business_documents", doc_id, user_id, org["id"] if org else None)
    owned = row.get("user_id") == user_id
    if not owned and not _can_access(user_id, org, "business_docs", "delete"):
        raise HTTPException(status_code=403, detail="You don't have permission to delete business documents")
    rdata = row.get("data") or {}
    storage_path   = rdata.get("storage_path")
    storage_bucket = rdata.get("storage_bucket") or "business-documents"
    has_file       = bool(rdata.get("has_file"))
    if not has_file or not storage_path:
        raise HTTPException(status_code=404, detail="No file attached to this document")
    if _own_file_ref_ok(row, storage_bucket, storage_path, "business-documents", "business-documents"):
        try:
            db.storage.from_(storage_bucket).remove([storage_path])
        except Exception as exc:
            logger.warning("Business documents storage remove failed (continuing metadata clear): %s", exc)
    else:
        logger.warning("business_documents file delete skipped a foreign storage ref on doc %s", doc_id)
    # Clear file metadata in data JSONB so the next loadFromBackend on any device
    # sees a clean state.
    new_data = dict(rdata)
    for k in ("storage_bucket", "storage_path", "original_file_name", "mime_type", "file_size", "file_size_bytes", "uploaded_at"):
        new_data.pop(k, None)
    new_data["has_file"] = False
    db.table("business_documents").update({"data": new_data}).eq("id", doc_id).execute()
    return {"deleted_file": True, "doc_id": doc_id}


_simple_router("business_documents")


_simple_router("finance_records")


# ── Realtime org broadcast ────────────────────────────────────────────────────
# Notify org teammates of data changes over Supabase Realtime Broadcast so their
# dashboards update live (within ~1-2s) instead of waiting for the 60s poll.
# Broadcast (not postgres_changes) is used deliberately: table RLS is owner-only
# (auth.uid() = user_id), so a teammate would never receive another member's row
# events via postgres_changes. The backend is the single write authority, already
# knows org membership, and emits here with the service key. Best-effort — every
# failure is swallowed so a Realtime hiccup never affects the write path.
_REALTIME_BROADCAST_TIMEOUT = 2.0  # seconds; tight so a stall can't hang /api/sync

def _broadcast_org_changes(org_id: str, changes: list[tuple], by: str) -> None:
    """changes: list of (entity:str, op:'upsert'|'delete', records:list[dict]).

    Builds the Realtime messages and dispatches the HTTP POST on a daemon thread
    so the (synchronous) httpx call never blocks the async request's event loop.
    """
    if not org_id or not changes:
        return
    supabase_url = os.getenv("SUPABASE_URL", "")
    service_key  = os.getenv("SUPABASE_SERVICE_KEY", "")
    if not supabase_url or not service_key:
        return
    messages = []
    for entity, op, records in changes:
        slim = [r for r in (records or []) if isinstance(r, dict) and r.get("id")]
        if not slim and op != "delete":
            continue
        messages.append({
            "topic":   f"org:{org_id}",
            "event":   "entity_change",
            "private": True,
            "payload": {"entity": entity, "op": op, "records": slim, "by": by},
        })
    if not messages:
        return

    def _send():
        try:
            import httpx as _httpx
            _httpx.post(
                f"{supabase_url}/realtime/v1/api/broadcast",
                headers={
                    "apikey":        service_key,
                    "Authorization": f"Bearer {service_key}",
                    "Content-Type":  "application/json",
                },
                json={"messages": messages},
                timeout=_REALTIME_BROADCAST_TIMEOUT,
            )
        except Exception:
            logging.getLogger("uvicorn.error").debug("realtime broadcast failed", exc_info=True)

    try:
        import threading as _threading
        _threading.Thread(target=_send, daemon=True).start()
    except Exception:
        logging.getLogger("uvicorn.error").debug("realtime broadcast thread spawn failed", exc_info=True)

def _broadcast_org_change(org_id: str, entity: str, op: str, records: list, by: str) -> None:
    """Single-entity convenience wrapper around _broadcast_org_changes."""
    _broadcast_org_changes(org_id, [(entity, op, records)], by)


# ── Bulk Sync (localStorage migration) ────────────────────────────────────────
# When a user first logs into the backend version, we import all their
# localStorage data in one shot.

@app.post("/api/sync")
@limiter.limit(SYNC_LIMIT)
async def bulk_sync(request: Request, user_id: str = Depends(get_current_user_id), org: dict | None = Depends(get_caller_org)):
    """
    Accept a full localStorage export and upsert all entities.
    Body shape mirrors the backup export format from dashboard.html.
    Returns counts of records synced per entity.
    org_id is stamped on every record so org members' data is visible to the team.
    """
    body = await request.json()
    db = get_db()
    org_id = org["id"] if org else None
    counts: dict[str, int] = {}
    rejected: list[dict] = []  # entities skipped due to lack of permission
    # Records whose number the server settled (number_guard.py): {entity, id, from, to}.
    renumbered: list[dict] = []

    # Permission gate for bulk-sync. The dashboard's bgSync mechanism is the
    # primary write path for almost every entity — without this gate, our
    # carefully-gated PUT endpoints are bypassed in practice. Soft-skip on
    # denial so a single rejected entity does not block the rest of the sync.
    def _gate(entity_key: str, domain: str) -> bool:
        if not org:
            return True  # solo user
        if org.get("owner_user_id") == user_id:
            return True  # owner: full access
        if _can_access(user_id, org, domain, "edit"):
            return True
        rejected.append({
            "entity": entity_key,
            "domain": domain,
            "reason": f"You don't have permission to edit {domain.replace('_', ' ')}",
        })
        return False

    def bulk_upsert(table: str, records: list[dict], row_builder, read_status: bool = False, label: str | None = None,
                    record_gate=None, written: list | None = None, record_merge=None, owner_only_updates: bool = False,
                    stored_data_when=None, settle_numbers: bool = False):
        # `label` is the body key the SPA sent (e.g. "groups" for project_groups).
        # Rejections MUST carry it: the client skips committing its sync snapshot
        # per body key, and the broadcast below skips per body key — labelled with
        # the table name, a rejected list was marked synced on the client AND
        # broadcast to teammates although it was never written.
        #
        # record_gate(rec_id, incoming, stored_data) -> refusal reason | None:
        # an optional PER-RECORD permission gate (crew), run after the
        # ownership check. `stored_data` is the existing row's data ({} if
        # null), or None when the row is new — the stored `data` is fetched
        # only when a gate is given. A refused record is soft-skipped with the
        # same {entity, id, reason} entry as the ownership skip.
        # written: optional list that receives every record actually upserted.
        # record_merge(rec_id, incoming, stored_data) -> record to store: runs
        # after the gate for tables that merge with the stored copy instead of
        # replacing it (crew — crew_merge.py). Needs the stored `data` too.
        # stored_data_when(existing_row, incoming) -> bool: fetch the stored
        # `data` only for the rows it selects, in a second narrow query, instead
        # of for every row in the request (invoices: only a paid row that is
        # being sent as not paid). Rows it does not select reach the gate and
        # the merge with stored data {}. It runs before the ownership check and
        # decides only what is READ; nothing is used until that check has passed.
        # settle_numbers: the record carries a number (number_guard.py). A stored
        # record keeps the number it has, whatever was sent; a NEW record whose
        # number another record of the company holds gets the next one. The stored number rides
        # in the ownership read; the company's numbers are read once, and only
        # when the request holds a new numbered record. What was changed goes
        # into `renumbered`.
        entity_label = label or table
        if not records:
            return 0
        # Filter out records with missing or malformed IDs before touching the DB.
        # Use _SAFE_ENTITY_ID_RE (not _UUID_RE) so that project-board entities
        # with non-UUID IDs (groups: 'g'+timestamp, tasks: 'tk'+timestamp) are
        # not silently dropped. UUID-format IDs still match this pattern.
        valid = [r for r in records if isinstance(r, dict) and _SAFE_ENTITY_ID_RE.match(str(r.get("id") or ""))]
        if not valid:
            return 0
        ids = [str(r["id"]) for r in valid]
        existing_map: dict[str, dict] = {}
        lookup_ok = False
        select_cols = "id, user_id, org_id, status" if read_status else "id, user_id, org_id"
        number_key, number_column = _NUMBERED[table] if settle_numbers else (None, None)
        if number_column:
            select_cols += ", " + number_column
        numbers: _Numbers | None = None
        numbers_unread = False
        if (record_gate is not None or record_merge is not None) and stored_data_when is None:
            select_cols += ", data"
        # Rows whose stored record was asked for and did not come back (deleted
        # between the two reads, or a short answer): not written this time.
        unread: set[str] = set()
        try:
            chk = db.table(table).select(select_cols).in_("id", ids).execute()
            existing_map = {row["id"]: row for row in (chk.data or [])}
            if stored_data_when is not None and existing_map:
                incoming_by_id = {str(r["id"]): r for r in valid}
                need = [rid for rid, row in existing_map.items() if stored_data_when(row, incoming_by_id.get(rid) or {})]
                if need:
                    more = db.table(table).select("id, data").in_("id", need).execute()
                    for row in (more.data or []):
                        if row.get("id") in existing_map:
                            existing_map[row["id"]]["data"] = row.get("data")
                    unread = {rid for rid in need if "data" not in existing_map[rid]}
            lookup_ok = True
        except Exception as exc:
            logger.error(
                "bulk_upsert ownership lookup failed — skipping %s (%d records) | %s: %s",
                table, len(valid), type(exc).__name__, exc,
            )
            rejected.append({
                "entity": entity_label,
                "reason": "Ownership verification unavailable — this entity was not synced. It will retry automatically.",
            })
            return 0
        rows = []
        kept: list[dict] = []
        for r in valid:
            rec_id = str(r["id"])
            ex = existing_map.get(rec_id)
            if ex:
                is_owner = ex.get("user_id") == user_id
                in_org   = bool(org_id and ex.get("org_id") == org_id)
                if not is_owner and not in_org:
                    rejected.append({
                        "entity": entity_label,
                        "id": rec_id,
                        "reason": "Record belongs to another user",
                    })
                    continue
                if owner_only_updates and not is_owner:
                    rejected.append({
                        "entity": entity_label,
                        "id": rec_id,
                        "reason": "Only the person who recorded this can change it",
                    })
                    continue
            if rec_id in unread:
                rejected.append({
                    "entity": entity_label,
                    "id": rec_id,
                    "reason": "The stored record could not be read, so this one was not synced. It will retry automatically.",
                })
                continue
            if record_gate is not None:
                refusal = record_gate(rec_id, r, (ex.get("data") or {}) if ex else None)
                if refusal:
                    rejected.append({
                        "entity": entity_label,
                        "id": rec_id,
                        "reason": refusal,
                    })
                    continue
            if record_merge is not None:
                r = record_merge(rec_id, r, (ex.get("data") or {}) if ex else None)
            if number_key is not None:
                change = None
                if ex:
                    # A stored record is never given another number: it keeps
                    # the one it has, and one stored without a number is stored
                    # as sent. Only a NEW record is settled below.
                    r, change = _keep_stored_number(table, r, ex.get(number_column))
                elif _as_record_number(r.get(number_key)) is not None and not _is_sample_record(r):
                    if numbers is None and not numbers_unread:
                        try:
                            numbers = _numbers_in_use(table, user_id, org_id)
                        except Exception as exc:
                            numbers_unread = True
                            logger.error("bulk_upsert number check failed | %s | %s: %s", table, type(exc).__name__, exc)
                    if numbers is None:
                        # Not written this time: storing it unchecked is how two
                        # records came to share a number. The app sends it again.
                        rejected.append({
                            "entity": entity_label,
                            "id": rec_id,
                            "reason": "This record's number could not be checked, so it was not synced. It will retry automatically.",
                        })
                        continue
                    try:
                        r, change = numbers.settle(r)
                    except _NoNumberLeft:
                        # Never stored under a number another record holds.
                        rejected.append({
                            "entity": entity_label,
                            "id": rec_id,
                            "reason": "This record's number is already in use and no number is left to give it.",
                        })
                        continue
                if change:
                    renumbered.append(dict(change, entity=entity_label))
            kept.append(r)
            if ex:
                built = row_builder(r)
                built["user_id"] = ex["user_id"]
                built["org_id"]  = ex.get("org_id") or org_id
                rows.append(built)
            else:
                rows.append(row_builder(r))
        if not rows:
            return 0
        db.table(table).upsert(rows).execute()
        if written is not None:
            written.extend(kept)
        return len(rows)

    denied_task_deletes: list[dict] = []
    if "groups" in body and isinstance(body["groups"], list):
        _in_groups = [g for g in body["groups"] if isinstance(g, dict) and _SAFE_ENTITY_ID_RE.match(str(g.get("id") or ""))]
        _gids = [str(g["id"]) for g in _in_groups]
        _stored: dict[str, dict] = {}
        _owners: dict[str, str] = {}
        if _gids:
            try:
                _res = db.table("project_groups").select("id, user_id, org_id, data").in_("id", _gids).execute()
                for _row in (_res.data or []):
                    # Only rows the caller can reach feed the merge; anything
                    # else is rejected by bulk_upsert's ownership guard anyway.
                    if _row.get("user_id") == user_id or (org_id and _row.get("org_id") == org_id):
                        _stored[str(_row["id"])] = _row.get("data") or {}
                        _owners[str(_row["id"])] = _row.get("user_id")
            except Exception as exc:
                logger.warning("project_groups merge lookup failed: %s: %s", type(exc).__name__, exc)
        _is_lead = (not org) or org.get("owner_user_id") == user_id or _can_access(user_id, org, "jobs", "delete")
        try:
            _merged, denied_task_deletes = merge_groups(_in_groups, _stored, _owners, user_id, _is_lead)
        except Exception as exc:
            # Isolate like finance_records/business_documents: an unexpected
            # payload shape must not 500 the whole sync. Nothing is written for
            # groups; the client keeps them dirty and retries.
            logger.error("project_groups merge failed: %s: %s", type(exc).__name__, exc)
            rejected.append({"entity": "groups", "reason": "Task lists could not be merged — they will retry automatically."})
            _merged = []
        body["groups"] = _merged   # broadcast what is written, not what was sent
        counts["groups"] = bulk_upsert("project_groups", _merged, label="groups", row_builder=lambda r: {
            "id": r["id"], "user_id": user_id, "org_id": org_id,
            "name": r.get("name", ""),
            "color": r.get("color", ""),
            "collapsed": r.get("collapsed", False),
            "sort_order": r.get("sort_order", 0),
            "data": r,
        })

    # Invoices. A payment the server holds is kept unless the save shows it knew
    # about it (invoice_guard.py): the app names the payment in `_payBase` when
    # it deliberately un-pays; a copy loaded before the payment cannot. The
    # status column and `data` are both written from the merged record.
    invoices_written: list[dict] = []
    jobs_written: list[dict] = []
    quotes_written: list[dict] = []
    requests_written: list[dict] = []
    kept_paid: list[dict] = []
    _column_paid: set[str] = set()

    def _invoice_at_stake(existing_row, incoming):
        # The stored record is read only where a payment is at stake: the status
        # column says paid and the incoming copy does not. Every other save
        # costs what it cost before (no `data` in the ownership lookup).
        if existing_row.get("status") == "paid" and incoming.get("status") != "paid":
            _column_paid.add(str(existing_row.get("id")))
            return True
        return False

    def _invoice_merge(rec_id, incoming, stored):
        # The status column is the authority for "paid". A record whose `data`
        # lags behind it (a payment landing while another route was between its
        # read and its write) is still a paid invoice.
        if rec_id in _column_paid and isinstance(stored, dict) and stored.get("status") != "paid":
            stored = dict(stored, status="paid")
        record, kept = _keep_invoice_payment(stored, incoming)
        if kept:
            kept_paid.append(_invoice_kept_view(record))
        return record

    if "invoices" in body and _gate("invoices", "invoices"):
        counts["invoices"] = bulk_upsert("invoices", body["invoices"], lambda r: {
            "id": r["id"], "user_id": user_id, "org_id": org_id,
            "invoice_num": r.get("invoiceNum"), "status": r.get("status", "draft"),
            "issued_date": r.get("issuedDate") or None, "data": r,
        }, read_status=True, record_merge=_invoice_merge, written=invoices_written,
            stored_data_when=_invoice_at_stake, settle_numbers=True)

    # Jobs. A save names what this device changed (`_jobDiff`, job_merge.py);
    # the stored job is read for those saves only and only what this device
    # changed is applied to it, so a copy as old as an open workspace never
    # removes what another device added. A save without it is stored as sent.
    # `merged_jobs` hands the merged copy back to the device that saved.
    _merged_job_ids: set[str] = set()
    _job_row_owner: dict[str, str] = {}

    def _job_has_diff(existing_row, incoming):
        if not isinstance(incoming.get(_JOB_DIFF_KEY), dict):
            return False
        _job_row_owner[str(existing_row.get("id"))] = existing_row.get("user_id")
        return True

    def _job_merge(rec_id, incoming, stored):
        record, kept_more = _merge_job(incoming, stored)
        if kept_more:
            _merged_job_ids.add(str(rec_id))
        return record

    if "jobs" in body and _gate("jobs", "jobs"):
        counts["jobs"] = bulk_upsert("jobs", body["jobs"], lambda r: {
            "id": r["id"], "user_id": user_id, "org_id": org_id,
            "job_num": r.get("jobNum"), "status": r.get("status", "upcoming"), "data": r,
        }, read_status=True, written=jobs_written, record_merge=_job_merge,
            stored_data_when=_job_has_diff, settle_numbers=True)

    # Quotes
    if "quotes" in body and _gate("quotes", "quotes"):
        counts["quotes"] = bulk_upsert("quotes", body["quotes"], lambda r: {
            "id": r["id"], "user_id": user_id, "org_id": org_id,
            "quote_num": r.get("quoteNum"), "status": r.get("status", "draft"), "data": r,
        }, read_status=True, written=quotes_written, settle_numbers=True)

    # Requests
    if "requests" in body and _gate("requests", "requests"):
        counts["requests"] = bulk_upsert("requests", body["requests"], lambda r: {
            "id": r["id"], "user_id": user_id, "org_id": org_id,
            "req_num": r.get("reqNum"), "status": r.get("status", "new"), "data": r,
        }, read_status=True, written=requests_written, settle_numbers=True)

    # Clients
    if "clients" in body and _gate("clients", "clients"):
        counts["clients"] = bulk_upsert("clients", body["clients"], lambda r: {
            "id": r["id"], "user_id": user_id, "org_id": org_id, "data": r,
        })

    # Settings (always personal — org members save their own row, not gated)
    if "settings" in body:
        db.table("user_settings").upsert({"user_id": user_id, "data": body["settings"]}).execute()
        counts["settings"] = 1

    crew_written: list[dict] = []
    if "crew" in body:
        _crew_access = _CrewAccess(user_id, org)

        def _crew_gate(rec_id: str, incoming: dict, stored: dict | None) -> str | None:
            refusal = _crew_access.write_refusal(rec_id, incoming, stored)
            return refusal[1] if refusal else None

        # Merged with the stored copy, not replaced (crew_merge.py): two managers
        # logging hours for one worker no longer overwrite each other, approved
        # weeks can't be rewritten by a stale tab, and a redacted copy saved by a
        # role that can't see wages keeps the stored pay rate.
        _approved_cache: dict = {}

        def _crew_merge(rec_id: str, incoming: dict, stored: dict | None) -> dict:
            return _crew_access.prepare_record(incoming, stored, _approved_cache)

        counts["crew"] = bulk_upsert("crew", body["crew"], lambda r: {
            "id": r["id"], "user_id": user_id, "org_id": org_id, "data": r,
        }, label="crew", record_gate=_crew_gate, written=crew_written, record_merge=_crew_merge)

    # Simple entities — each maps body key to (table_name, permission_domain).
    simple_tables = {
        "estimates":            ("estimates",          "estimates"),
        "estimate_templates":   ("estimate_templates", "estimates"),
        "expenses":             ("expenses",           "expenses"),
        "materials":            ("materials",          "materials"),
    }
    for key, (table, domain) in simple_tables.items():
        if key in body and _gate(key, domain):
            counts[key] = bulk_upsert(table, body[key], lambda r: {
                "id": r["id"], "user_id": user_id, "org_id": org_id, "data": r,
            })

    # Finance records (Business Finance dashboard) — same shape as the simple
    # entities, but guarded: during the deploy window where the backend ships
    # before the finance_records migration has run in Supabase, a missing table
    # must not 500 the whole sync and take every other entity down with it.
    if "finance_records" in body and _gate("finance_records", "expenses"):
        try:
            counts["finance_records"] = bulk_upsert("finance_records", body["finance_records"], lambda r: {
                "id": r["id"], "user_id": user_id, "org_id": org_id, "data": r,
            })
        except Exception as exc:
            logging.getLogger("uvicorn.error").warning("sync: finance_records upsert failed (migration run yet?): %s", exc)
            rejected.append({"entity": "finance_records", "domain": "expenses",
                             "reason": "Finance storage is not provisioned yet — run the finance_records migration."})

    # Business Documents (org-wide document library) — all metadata lives in data
    # JSONB (no typed columns). Same migration-window guard as finance_records so a
    # missing table doesn't 500 the whole sync.
    if "business_documents" in body and _gate("business_documents", "business_docs"):
        try:
            counts["business_documents"] = bulk_upsert("business_documents", body["business_documents"], lambda r: {
                "id": r["id"], "user_id": user_id, "org_id": org_id, "data": r,
            })
        except Exception as exc:
            logging.getLogger("uvicorn.error").warning("sync: business_documents upsert failed (migration run yet?): %s", exc)
            rejected.append({"entity": "business_documents", "domain": "business_docs",
                             "reason": "Business Documents storage is not provisioned yet — run the business_documents migration."})

    # Notify org teammates of what changed so their dashboards update live.
    # Skip personal entities (settings) and anything the permission gate rejected.
    if org_id:
        # crew is broadcast from crew_written (exactly what was upserted), so a
        # per-record crew rejection (it carries an id) must not drop the
        # accepted rest; a key-level crew rejection (no id) still skips it.
        _rejected_keys = {r.get("entity") for r in rejected
                          if r.get("entity") and not (r.get("entity") == "crew" and r.get("id"))}
        _changes = []
        for _ent, _cnt in counts.items():
            if _ent == "settings" or _ent in _rejected_keys or not _cnt or _ent in _UNBROADCAST_TABLES:
                continue
            if _ent == "crew":
                # Refused records never leave the server; payroll docs travel
                # as their own entity (see _CREW_PAYROLL_ENTITY).
                _by_ent: dict[str, list] = {}
                for _rec in crew_written:
                    # Wages never ride the org-wide channel (see _CrewRowPolicy.broadcast_record).
                    _by_ent.setdefault(_crew_broadcast_entity(_rec.get("id"), _rec), []).append(redact_crew_data(_rec))
                _changes.extend((_e, "upsert", _rs) for _e, _rs in _by_ent.items())
                continue
            # Invoices, jobs, quotes and requests go to teammates as they were
            # STORED (a kept payment, a settled number, no wire-only field), not
            # as they were received.
            _stored_lists = {"invoices": invoices_written, "jobs": jobs_written,
                             "quotes": quotes_written, "requests": requests_written}
            _recs = _stored_lists[_ent] if _ent in _stored_lists else body.get(_ent)
            if isinstance(_recs, list) and _recs:
                _changes.append((_ent, "upsert", _recs))
        if _changes:
            _broadcast_org_changes(org_id, _changes, user_id)

    # kept_paid: invoices whose stored payment was kept over a copy that did not
    # know about it. The app puts the payment on its copy and tells the user.
    # renumbered: records whose number was settled here; the app puts the number
    # on its copy and tells the person.
    # merged_jobs: jobs stored with more than this save carried (what another
    # device added, kept); the app takes that copy.
    # Only to someone who may read the job: its owner, or anyone with jobs.view
    # (edit alone does not let a member read a teammate's job; security review).
    _sees_jobs = (not org or org.get("owner_user_id") == user_id
                  or (_merged_job_ids and _can_access(user_id, org, "jobs", "view")))
    merged_jobs = [r for r in jobs_written if str(r.get("id")) in _merged_job_ids
                   and (_sees_jobs or _job_row_owner.get(str(r.get("id"))) == user_id)]
    return {"synced": counts, "rejected": rejected, "user_id": user_id,
            "denied_task_deletes": denied_task_deletes, "kept_paid": kept_paid,
            "renumbered": renumbered, "merged_jobs": merged_jobs}


_EXPORT_STRIP_SETTINGS_KEYS = _SETTINGS_CREDENTIAL_KEYS


@app.get("/api/export")
@limiter.limit("3/hour")
async def export_all_data(
    request: Request,
    user_id: str = Depends(get_current_user_id),
    org: dict | None = Depends(get_caller_org),
    role: str = Depends(get_caller_role),
    perms: dict = Depends(get_caller_permissions),
):
    """
    Authoritative role-tiered account export.

    Scope matrix:
      - owner / admin → full scope: all org records (requests, quotes, jobs,
        invoices, expenses, estimates, estimate_templates, clients, crew,
        materials, documents, project_groups, tasks, tax_*), receipts,
        counters, settings (minus credentials), and org billing metadata.
      - member → operational scope: the same operational tables but finance
        tables (invoices, expenses, estimates, estimate_templates, receipts,
        tax_*) are withheld — only the caller's own rows are returned in any
        finance table, and the cross-member org share is skipped.

    """
    db = get_db()
    org_id = org["id"] if org else None
    finance_ok = _role_can_see_finance(role)

    def fetch(table: str) -> list:
        rows = _list_org_aware(table, user_id, org_id, caller_role=role)
        return [r.get("data") for r in rows if r.get("data")]

    data: dict = {
        # Core operational data — returned to all roles
        "requests":       fetch("requests"),
        "jobs":           fetch("jobs"),
        "quotes":         fetch("quotes"),
        "clients":        fetch("clients"),
        "crew":           [r["data"] for r in _CREW_ROW_POLICY.list_rows("crew", user_id, org, perms, {"payroll"},
                                                                         ignore_plan=True)
                           if r.get("data")],
        "materials":      fetch("materials"),
        "project_groups": fetch("project_groups"),
        "tasks":          fetch("tasks"),
    }

    # Finance-sensitive tables — owner/admin only
    if finance_ok:
        # Invoices retain public_token so imports can restore invoice-sharing links
        inv_rows = _list_org_aware("invoices", user_id, org_id, caller_role=role)
        invoices_out = []
        for r in inv_rows:
            inv = dict(r.get("data") or {})
            if r.get("public_token"):
                inv["public_token"] = r["public_token"]
            invoices_out.append(inv)
        data["invoices"]           = invoices_out
        data["expenses"]           = fetch("expenses")
        data["estimates"]          = fetch("estimates")
        data["estimate_templates"] = fetch("estimate_templates")
        data["finance_records"]    = fetch("finance_records")

        # Payment receipts — caller's own rows only (never org-wide)
        try:
            recs = (
                db.table("receipts")
                .select("*")
                .eq("user_id", user_id)
                .order("paid_at", desc=True)
                .execute()
            )
            data["receipts"] = recs.data or []
        except Exception:
            data["receipts"] = []

        # Business-sequential counters (invoice_num, job_num, etc.)
        try:
            counters = db.table("user_counters").select("*").eq("user_id", user_id).execute()
            data["counters"] = counters.data or []
        except Exception:
            data["counters"] = []

    # Settings (credentials stripped) — always included so the user's
    # preferences travel with their data.
    try:
        s_res = db.table("user_settings").select("data").eq("user_id", user_id).execute()
        raw_settings = (s_res.data[0].get("data") if s_res.data else {}) or {}
        safe_settings = {k: v for k, v in raw_settings.items() if k not in _EXPORT_STRIP_SETTINGS_KEYS}
        data["settings"] = safe_settings
    except Exception:
        data["settings"] = {}

    # Organization metadata — membership info for all roles; billing for admins only.
    organization: dict | None = None
    if org:
        organization = {
            "id":   org.get("id"),
            "name": org.get("name"),
            "role": role,
        }
        if finance_ok:
            organization["plan"]                        = org.get("plan")
            organization["stripe_subscription_status"]  = org.get("stripe_subscription_status")
            organization["trial_ends_at"]               = org.get("trial_ends_at")
            organization["member_cap"]                  = org.get("member_cap")

    excludes = [
        "payment_connection_tokens",
        "file_attachments",
    ]
    if not finance_ok:
        excludes.append("finance_tables")
        excludes.append("other_members_rows")

    return {
        "version":      1,
        "app":          "cmp",
        "exported_at":  datetime.utcnow().isoformat() + "Z",
        "user_id":      user_id,
        "org_id":       org_id,
        "role":         role,
        "scope":        "full" if finance_ok else "operational",
        "excludes":     excludes,
        "organization": organization,
        "data":         data,
    }


# ── Receipts ───────────────────────────────────────────────────────────────────

@app.get("/api/receipts")
@limiter.limit(GENERAL_LIMIT)
async def list_receipts(request: Request, user_id: str = Depends(get_current_user_id)):
    """
    Return all payment receipts for the authenticated user, newest first.
    Each row includes sent/failed status so the dashboard can show a resend button.
    """
    db  = get_db()
    res = (
        db.table("receipts")
        .select("*")
        .eq("user_id", user_id)
        .order("paid_at", desc=True)
        .limit(200)
        .execute()
    )
    return {"receipts": res.data or []}


@app.post("/api/receipts/{receipt_id}/resend")
@limiter.limit(MESSAGING_LIMIT)
async def resend_receipt(receipt_id: str, request: Request, user_id: str = Depends(get_current_user_id)):
    """
    Resend a specific receipt (both client and owner copies).
    Re-uses the same receipt row — updates receipt_sent / owner_notified / send_error in place.
    """
    db = get_db()

    # Verify ownership
    rec_res = (
        db.table("receipts")
        .select("*")
        .eq("id", receipt_id)
        .eq("user_id", user_id)
        .execute()
    )
    if not rec_res.data:
        raise HTTPException(status_code=404, detail="Receipt not found")
    rec = rec_res.data[0]

    # Fetch the live invoice data (may have been updated since payment)
    inv_res = (
        db.table("invoices")
        .select("data")
        .eq("id", rec["invoice_id"])
        .eq("user_id", user_id)
        .execute()
    )
    inv_data = inv_res.data[0]["data"] if inv_res.data else {}

    await _send_receipt(
        db=db,
        user_id=user_id,
        inv_id=rec["invoice_id"],
        inv_data=inv_data,
        payment_method=rec.get("payment_method") or "stripe",
        transaction_id=rec.get("transaction_id") or "",
        amount_paid=float(rec.get("amount_paid") or 0),
        receipt_id=receipt_id,          # update existing row, don't insert new one
    )
    return {"resent": True, "receipt_id": receipt_id}


# ── Internal helpers ──────────────────────────────────────────────────────────

def _org_member_cap(plan: str) -> int | None:
    return {"free": 1, "starter": 10, "pro": 20, "business": 50}.get(plan, 10)


def _plan_from_price_id(price_id: str) -> str:
    """Resolve a Stripe Price ID to a plan name using environment variables."""
    if price_id == os.getenv("STRIPE_PRICE_STARTER", ""):
        return "starter"
    if price_id == os.getenv("STRIPE_PRICE_PRO", ""):
        return "pro"
    if price_id == os.getenv("STRIPE_PRICE_BUSINESS", ""):
        return "business"
    return "starter"  # safe fallback


async def _stripe_billing(method: str, path: str, data: dict | None = None) -> dict:
    """Make a Stripe Billing API call via httpx. Returns parsed JSON."""
    import httpx
    key = os.getenv("STRIPE_PLATFORM_SECRET_KEY", "")
    async with httpx.AsyncClient(timeout=15.0) as client:
        r = await client.request(
            method,
            f"https://api.stripe.com/v1{path}",
            auth=(key, ""),
            data=data or {},
        )
        return r.json()


def _assert_org_admin(org: dict, user_id: str) -> None:
    """
    Raise 403 unless user_id is the org owner OR has org_settings.manage permission.

    Permission resolution lets owners customize this gate per-member: by default
    the 'ops' role grants org_settings.manage, mirroring the legacy 'admin' role.
    Owners always pass.
    """
    if org.get("owner_user_id") == user_id:
        return
    if _can_access(user_id, org, "org_settings", "manage"):
        return
    raise HTTPException(status_code=403, detail="Org settings permission required")


# ── POST /api/org/create ──────────────────────────────────────────────────────

@app.post("/api/org/create")
@limiter.limit(GENERAL_LIMIT)
async def org_create(body: OrgCreate, request: Request, user_id: str = Depends(get_current_user_id)):
    """
    Create an organization. The calling user becomes the owner.
    All of the caller's existing data rows are bulk-updated to set org_id.
    """
    db = get_db()

    # Prevent creating a second org
    existing = _get_org_for_user(user_id)
    if existing:
        raise HTTPException(status_code=409, detail="User already belongs to an organization")

    # Start in 'inactive' — trial only begins after Stripe Checkout completes
    # with a card on file (see /api/org/subscription/webhook). This prevents
    # users from getting a free 15-day Starter workspace by skipping checkout.
    try:
        org = db.table("organizations").insert({
            "name":                       body.name.strip(),
            "owner_user_id":              user_id,
            "plan":                       "starter",
            "stripe_subscription_status": "inactive",
            "trial_ends_at":              None,
            "member_cap":                 10,
        }).execute()
    except Exception as exc:
        err_str = str(exc)
        if "PGRST205" in err_str or "Could not find the table" in err_str:
            raise HTTPException(
                status_code=503,
                detail="Organization feature requires a database migration. Please apply supabase/schema.sql in your Supabase SQL editor."
            )
        raise HTTPException(status_code=500, detail=f"Failed to create organization: {err_str}")

    if not org.data:
        raise HTTPException(status_code=500, detail="Failed to create organization")
    org_row = org.data[0]
    org_id  = org_row["id"]

    # Owner's member row
    try:
        db.table("org_members").insert({
            "org_id":       org_id,
            "user_id":      user_id,
            "invited_email": "",  # owner — no invite email needed
            "role":         "owner",
            "invite_status": "accepted",
            "accepted_at":  datetime.utcnow().isoformat(),
        }).execute()
    except Exception as exc:
        err_str = str(exc)
        if "PGRST205" in err_str or "Could not find the table" in err_str:
            raise HTTPException(status_code=503, detail="Organization feature requires a database migration.")
        raise HTTPException(status_code=500, detail=f"Failed to create org member: {err_str}")

    # Bulk backfill: stamp org_id on all the owner's existing data rows
    _ORG_DATA_TABLES = [
        "clients", "invoices", "jobs", "quotes", "requests",
        "estimates", "expenses", "crew", "materials",
        "punch_lists", "project_groups", "tasks",
        "finance_records",
    ]
    for tbl in _ORG_DATA_TABLES:
        try:
            db.table(tbl).update({"org_id": org_id}).eq("user_id", user_id).is_("org_id", "null").execute()
        except Exception:
            pass  # table may not have org_id yet in older deployments — skip

    # Cache invalidation: this user's previous _get_org_for_user returned None;
    # the next call would otherwise serve the cached None for up to 60s and
    # break every org-scoped endpoint immediately after onboarding.
    _invalidate_user_cache(user_id)
    return org_row


# ── POST /api/org/backfill ────────────────────────────────────────────────────

_ORG_DATA_TABLES = [
    "clients", "invoices", "jobs", "quotes", "requests",
    "estimates", "expenses", "crew", "materials",
    "punch_lists", "project_groups", "tasks",
    "finance_records",
    "business_documents",
]

@app.post("/api/org/backfill")
@limiter.limit(GENERAL_LIMIT)
async def org_backfill(request: Request, user_id: str = Depends(get_current_user_id)):
    """
    Owner-only. Stamps org_id on all existing data rows that still have org_id = NULL.
    Safe to call multiple times (only touches rows where org_id IS NULL).
    Run once after deploying the org-aware multi-tenant update.
    """
    org = _get_org_for_user(user_id)
    if not org:
        raise HTTPException(status_code=404, detail="No organization found")
    if org.get("owner_user_id") != user_id:
        raise HTTPException(status_code=403, detail="Only the org owner can run a backfill")

    org_id  = org["id"]
    db      = get_db()
    updated = {}
    for tbl in _ORG_DATA_TABLES:
        try:
            res = db.table(tbl).update({"org_id": org_id}).eq("user_id", user_id).is_("org_id", "null").execute()
            updated[tbl] = len(res.data or [])
        except Exception:
            updated[tbl] = 0  # table may not have org_id column yet — skip silently

    return {"backfilled": updated, "org_id": org_id}


# ── GET /api/org/me ───────────────────────────────────────────────────────────

@app.get("/api/org/me")
@limiter.limit(GENERAL_LIMIT)
async def org_me(request: Request, user_id: str = Depends(get_current_user_id)):
    """
    Return the org the current user belongs to (owner or accepted member), or null.
    Includes: member_count, trial_ends_at, days_remaining_in_trial.
    Never returns stripe_customer_id or stripe_subscription_id.
    """
    org = _get_org_for_user(user_id)
    if not org:
        return None

    db  = get_db()
    members_res = (
        db.table("org_members")
        .select("id, user_id, role")
        .eq("org_id", org["id"])
        .eq("invite_status", "accepted")
        .execute()
    )
    accepted_members = members_res.data or []
    member_count = len(accepted_members)

    # Determine the current user's workspace role.
    # The org owner always gets role "owner".
    # Accepted members return their stored role value.
    my_role = "owner" if org.get("owner_user_id") == user_id else None
    if my_role is None:
        for m in accepted_members:
            if m.get("user_id") == user_id:
                my_role = m.get("role") or "member"
                break
        if my_role is None:
            my_role = "member"  # invited but not in accepted list yet

    from datetime import timezone
    days_remaining = None
    if org.get("trial_ends_at"):
        try:
            trial_end = datetime.fromisoformat(org["trial_ends_at"].replace("Z", "+00:00"))
            delta = trial_end - datetime.now(timezone.utc)
            days_remaining = max(0, delta.days)
        except Exception:
            pass

    # Effective permissions for THIS user — frontend reads this to gate UI.
    # Owner always gets all-true. Members get role defaults merged with stored overrides.
    my_permissions = _member_permissions(user_id, org)

    return {
        "id":                         org["id"],
        "name":                       org["name"],
        "plan":                       org["plan"],
        "stripe_subscription_status": org["stripe_subscription_status"],
        "trial_ends_at":              org["trial_ends_at"],
        "days_remaining_in_trial":    days_remaining,
        "member_count":               member_count,
        "member_cap":                 org["member_cap"],
        "domain_lock":                org["domain_lock"],
        "owner_user_id":              org["owner_user_id"],
        "created_at":                 org["created_at"],
        "my_role":                    my_role,
        "my_permissions":             my_permissions,
    }


# ── PATCH /api/org/settings ───────────────────────────────────────────────────

@app.patch("/api/org/settings")
@limiter.limit(GENERAL_LIMIT)
async def org_settings_update(body: OrgSettingsUpdate, request: Request, user_id: str = Depends(get_current_user_id)):
    """Owner-only. Update org name and/or domain_lock (domain_lock requires business plan)."""
    org = _get_org_for_user(user_id)
    if not org:
        raise HTTPException(status_code=404, detail="No organization found")
    if org["owner_user_id"] != user_id:
        raise HTTPException(status_code=403, detail="Only the owner can update org settings")

    updates: dict = {}
    if body.name is not None:
        updates["name"] = body.name.strip()
    if body.domain_lock is not None:
        if org["plan"] != "business":
            raise HTTPException(status_code=402, detail="domain_lock requires the Business plan")
        updates["domain_lock"] = body.domain_lock.strip() or None

    if not updates:
        return org

    db  = get_db()
    res = db.table("organizations").update(updates).eq("id", org["id"]).execute()
    # Bust the org's cached row for every member so subsequent reads see the
    # updated name / domain_lock immediately rather than serving the pre-edit
    # snapshot for up to 60s.
    _invalidate_org_cache(org["id"])
    return res.data[0] if res.data else org


# ── GET /api/org/members ──────────────────────────────────────────────────────

@app.get("/api/org/members")
@limiter.limit(GENERAL_LIMIT)
async def org_list_members(request: Request, user_id: str = Depends(get_current_user_id)):
    """
    Return all org_member rows for the caller's org (including pending invites).

    Each row carries:
      - permissions:           the raw stored override JSONB (null when using role defaults)
      - effective_permissions: the resolved permission dict (role defaults merged with overrides)
      - is_owner:              true for the org owner row (always full access, never editable)

    Frontend uses effective_permissions to populate the per-member toggle grid
    and the raw permissions field to detect "Custom" deviations from role defaults.
    """
    org = _get_org_for_user(user_id)
    if not org:
        raise HTTPException(status_code=404, detail="No organization found")

    db  = get_db()
    try:
        res = (
            db.table("org_members")
            .select("id, user_id, invited_email, role, invite_status, accepted_at, invited_at, permissions")
            .eq("org_id", org["id"])
            .order("invited_at")
            .execute()
        )
    except Exception:
        # Schema may not have permissions column yet — fall back to legacy select.
        res = (
            db.table("org_members")
            .select("id, user_id, invited_email, role, invite_status, accepted_at, invited_at")
            .eq("org_id", org["id"])
            .order("invited_at")
            .execute()
        )

    rows = res.data or []
    owner_id = org.get("owner_user_id")

    # Resolve effective permissions per accepted member. Pending/revoked rows
    # don't yet have a Supabase user_id, so just echo their stored override.
    out: list[dict] = []
    for r in rows:
        member_user_id = r.get("user_id")
        is_owner = bool(member_user_id) and member_user_id == owner_id
        # Resolve effective perms only for accepted members.
        if r.get("invite_status") == "accepted" and member_user_id:
            effective = _member_permissions(member_user_id, org)
        else:
            # Pending/revoked: synthesize from stored role for UI preview.
            role = (r.get("role") or "").strip().lower()
            if role in _LEGACY_ROLE_MAP:
                role = _LEGACY_ROLE_MAP[role]
            if role == "owner" or role not in _WS_ROLES:
                effective = _shallow_copy_perms(_ROLE_DEFAULT_PERMISSIONS.get("crew", {}))
            else:
                effective = _shallow_copy_perms(_ROLE_DEFAULT_PERMISSIONS.get(role, {}))
        out.append({
            **r,
            "is_owner":              is_owner,
            "effective_permissions": effective,
        })
    return out


async def _send_org_invite_email(email: str, org: dict, token: str) -> tuple[bool, str | None]:
    """
    Send the org-invite email via Resend. Returns (email_sent, email_error).

    Shared by POST /api/org/invite (initial send) and POST /api/org/invite/{id}/resend
    (resend pending invite). Error string is user-facing — passed straight to UI.
    """
    resend_key = os.getenv("RESEND_API_KEY", "")
    if not resend_key:
        logger.error("send_org_invite_email: skipped — RESEND_API_KEY not set")
        return False, "Email service unavailable — please contact support"

    from_email = os.getenv("RESEND_FROM_EMAIL", "")
    if not from_email:
        logger.error("send_org_invite_email: skipped — RESEND_FROM_EMAIL not set")
        return False, "Email service unavailable — please contact support"

    accept_url = f"https://app.example.com/login.html?invite_token={token}"
    import httpx as _hx
    try:
        r = await _hx.AsyncClient().post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {resend_key}", "Content-Type": "application/json"},
            json={
                "from":    f"Construction Platform <{from_email}>",
                "to":      [email],
                "subject": f"You've been invited to join {org['name']} on Construction Platform",
                "html":    (
                    f"<!DOCTYPE html><html><body style='font-family:-apple-system,sans-serif;background:#f4f5f7;padding:40px 0;margin:0'>"
                    f"<div style='max-width:480px;margin:0 auto;background:#fff;border-radius:12px;padding:40px;box-shadow:0 2px 8px rgba(0,0,0,.08)'>"
                    f"<div style='font-size:22px;font-weight:800;color:#0073ea;margin-bottom:24px'>Construction Platform</div>"
                    f"<h2 style='margin:0 0 8px;font-size:20px;color:#111'>You've been invited</h2>"
                    f"<p style='color:#555;margin:0 0 24px'>You've been invited to join <strong>{org['name']}</strong> on Construction Platform.</p>"
                    f"<a href='{accept_url}' style='display:inline-block;background:#0073ea;color:#fff;padding:12px 28px;"
                    f"border-radius:8px;text-decoration:none;font-weight:700;font-size:15px'>Accept Invitation</a>"
                    f"<p style='color:#aaa;font-size:12px;margin-top:28px'>Or copy this link:<br>"
                    f"<a href='{accept_url}' style='color:#0073ea;word-break:break-all'>{accept_url}</a></p>"
                    f"<p style='color:#ccc;font-size:11px;margin-top:24px;border-top:1px solid #eee;padding-top:16px'>"
                    f"If you didn't expect this invite, you can safely ignore this email.</p>"
                    f"</div></body></html>"
                ),
            },
            timeout=10.0,
        )
        if r.status_code in (200, 201):
            return True, None
        try:
            body = r.json()
            return False, body.get("message") or body.get("name") or r.text
        except Exception:
            return False, f"Resend HTTP {r.status_code}: {r.text[:200]}"
    except Exception as exc:
        return False, f"Network error contacting Resend: {exc}"


# ── POST /api/org/invite ──────────────────────────────────────────────────────

@app.post("/api/org/invite")
@limiter.limit(GENERAL_LIMIT)
async def org_invite(body: InviteCreate, request: Request, user_id: str = Depends(get_current_user_id)):
    """
    Invite a new member by email. Owner or admin only.
    Enforces: member cap, domain lock, no duplicate pending invites.
    Sends invite email via Resend if RESEND_API_KEY is set.
    Always returns invite_token for testing/debugging.
    """
    org = _get_org_for_user(user_id)
    if not org:
        raise HTTPException(status_code=404, detail="No organization found")
    _assert_org_admin(org, user_id)

    db    = get_db()
    email = body.email.lower().strip()

    # Domain lock check
    if org.get("domain_lock"):
        domain = email.split("@")[-1]
        if domain != org["domain_lock"].lstrip("@"):
            raise HTTPException(status_code=403, detail=f"Only @{org['domain_lock']} emails can be invited")

    # Duplicate check
    existing = (
        db.table("org_members")
        .select("id")
        .eq("org_id", org["id"])
        .eq("invited_email", email)
        .eq("invite_status", "pending")
        .execute()
    )
    if existing.data:
        raise HTTPException(status_code=409, detail="A pending invite already exists for this email")

    # Member cap check (accepted + pending)
    if org["member_cap"] is not None:
        count_res = (
            db.table("org_members")
            .select("id")
            .eq("org_id", org["id"])
            .in_("invite_status", ["accepted", "pending"])
            .execute()
        )
        if len(count_res.data or []) >= org["member_cap"]:
            raise HTTPException(status_code=402, detail=f"Member cap ({org['member_cap']}) reached — upgrade to add more")

    # Create invite row (token auto-generated by DB default)
    inv = db.table("org_members").insert({
        "org_id":       org["id"],
        "invited_email": email,
        "role":         "member",
        "invite_status": "pending",
    }).execute()

    if not inv.data:
        raise HTTPException(status_code=500, detail="Failed to create invite")
    invite_row = inv.data[0]
    token = invite_row["invite_token"]

    email_sent, email_error = await _send_org_invite_email(email, org, token)
    return {"invite_token": token, "invited_email": email, "org_id": org["id"], "email_sent": email_sent, "email_error": email_error}


# ── POST /api/org/invite/{member_id}/resend ──────────────────────────────────

@app.post("/api/org/invite/{member_id}/resend")
@limiter.limit(GENERAL_LIMIT)
async def org_invite_resend(member_id: str, request: Request, user_id: str = Depends(get_current_user_id)):
    """
    Re-send the invitation email for an existing pending invite.
    Owner or org_settings.manage required (via _assert_org_admin).

    Reuses the existing invite_token — no new row, no new token. Only sends
    if invite_status is 'pending'; accepted or revoked rows return 409.
    Useful when the original email was lost, filtered, or never delivered.
    """
    org = _get_org_for_user(user_id)
    if not org:
        raise HTTPException(status_code=404, detail="No organization found")
    _assert_org_admin(org, user_id)

    db  = get_db()
    row = (
        db.table("org_members")
        .select("id, invited_email, invite_token, invite_status")
        .eq("id", member_id)
        .eq("org_id", org["id"])
        .execute()
    )
    if not row.data:
        raise HTTPException(status_code=404, detail="Invite not found")

    member = row.data[0]
    if member.get("invite_status") != "pending":
        raise HTTPException(status_code=409, detail="Can only resend pending invitations")

    email = member["invited_email"]
    token = member["invite_token"]
    email_sent, email_error = await _send_org_invite_email(email, org, token)
    return {"invite_token": token, "invited_email": email, "email_sent": email_sent, "email_error": email_error}


# ── DELETE /api/org/members/{member_id} ──────────────────────────────────────

@app.delete("/api/org/members/{member_id}")
@limiter.limit(GENERAL_LIMIT)
async def org_revoke_member(member_id: str, request: Request, user_id: str = Depends(get_current_user_id)):
    """
    Hard-delete the org_members row. Used for any of: cancel pending invite,
    revoke accepted member, or clean up an already-revoked legacy row.

    Owner/admin only. The owner row cannot be deleted (org owners can't remove
    themselves; org deletion is a separate flow).

    The row is removed from the table — there is no soft-delete state. If you
    need an audit trail later, capture it server-side at the audit log layer
    rather than in org_members.
    """
    org = _get_org_for_user(user_id)
    if not org:
        raise HTTPException(status_code=404, detail="No organization found")
    _assert_org_admin(org, user_id)

    db  = get_db()
    row = (
        db.table("org_members")
        .select("*")
        .eq("id", member_id)
        .eq("org_id", org["id"])
        .execute()
    )
    if not row.data:
        raise HTTPException(status_code=404, detail="Member not found")

    member = row.data[0]
    if member.get("user_id") == user_id:
        raise HTTPException(status_code=403, detail="Owner cannot remove themselves")
    if (member.get("role") == "owner"
            or (member.get("user_id") and str(member.get("user_id")) == str(org.get("owner_user_id") or ""))):
        raise HTTPException(status_code=403, detail="The owner cannot be removed")

    db.table("org_members").delete().eq("id", member_id).execute()
    # If this row was for an accepted member, evict their cache so their next
    # request reflects the revocation immediately (and their org becomes None
    # rather than continuing to hit cached data they no longer have access to).
    if member.get("user_id"):
        _invalidate_user_cache(member["user_id"])
    return {"deleted": True}


# ── PATCH /api/org/members/{member_id} ───────────────────────────────────────

@app.patch("/api/org/members/{member_id}")
@limiter.limit(GENERAL_LIMIT)
async def org_update_member_role(
    member_id: str,
    body: OrgMemberRoleUpdate,
    request: Request,
    user_id: str = Depends(get_current_user_id),
):
    """
    Owner-only. Update a member's workspace role.
    The org owner cannot change their own role (always 'owner').
    """
    org = _get_org_for_user(user_id)
    if not org:
        raise HTTPException(status_code=404, detail="No organization found")
    if org.get("owner_user_id") != user_id:
        raise HTTPException(status_code=403, detail="Only the org owner can update member roles")

    db  = get_db()
    row = (
        db.table("org_members")
        .select("id, user_id, role")
        .eq("id", member_id)
        .eq("org_id", org["id"])
        .execute()
    )
    if not row.data:
        raise HTTPException(status_code=404, detail="Member not found in this organization")

    member = row.data[0]
    if member.get("user_id") == user_id:
        raise HTTPException(status_code=403, detail="Cannot change your own role")

    updated = (
        db.table("org_members")
        .update({"role": body.workspace_role})
        .eq("id", member_id)
        .execute()
    )
    # Bust the affected member's role cache so their next request reflects the
    # new role immediately. Their stored-perms cache is unaffected by a role
    # change so we don't need to touch _PERMS_CACHE.
    if member.get("user_id"):
        for k in [k for k in _ROLE_CACHE if k[0] == member["user_id"]]:
            _ROLE_CACHE.pop(k, None)
    return updated.data[0] if updated.data else {"id": member_id, "role": body.workspace_role}


# ── PATCH /api/org/members/{member_id}/permissions ────────────────────────────

@app.patch("/api/org/members/{member_id}/permissions")
@limiter.limit(GENERAL_LIMIT)
async def org_update_member_permissions(
    member_id: str,
    body: OrgMemberPermissionsUpdate,
    request: Request,
    user_id: str = Depends(get_current_user_id),
):
    """
    Update a member's per-domain permission overrides. Owner or org_settings.manage required.

    Pass `permissions: null` (or omit) to reset the member back to role defaults
    (clears the override JSONB column). Otherwise the payload is validated:
    unknown domains/actions are silently dropped, values are coerced to bool.

    The org owner's permissions are NOT editable — owners always have full access.
    Members cannot edit their own permissions (prevents privilege escalation even
    when they hold org_settings.manage).
    """
    org = _get_org_for_user(user_id)
    if not org:
        raise HTTPException(status_code=404, detail="No organization found")
    _assert_org_admin(org, user_id)  # owner OR org_settings.manage

    db  = get_db()
    row = (
        db.table("org_members")
        .select("id, user_id, role")
        .eq("id", member_id)
        .eq("org_id", org["id"])
        .execute()
    )
    if not row.data:
        raise HTTPException(status_code=404, detail="Member not found in this organization")

    member = row.data[0]
    member_user_id = member.get("user_id")

    # Owner row is uneditable.
    if member_user_id and member_user_id == org.get("owner_user_id"):
        raise HTTPException(status_code=403, detail="The owner's permissions cannot be edited")

    # Self-edit prevention — a non-owner with org_settings.manage cannot edit their own row.
    if member_user_id == user_id:
        raise HTTPException(status_code=403, detail="You cannot edit your own permissions")

    # Validate / normalize payload. None means "reset to role defaults".
    cleaned: dict | None = None
    if body.permissions is not None:
        cleaned = _validate_permissions_payload(body.permissions)

    try:
        updated = (
            db.table("org_members")
            .update({"permissions": cleaned})
            .eq("id", member_id)
            .execute()
        )
    except Exception as exc:
        err = str(exc)
        if "permissions" in err and ("column" in err.lower() or "PGRST" in err):
            raise HTTPException(
                status_code=503,
                detail="Permissions feature requires a database migration. Please apply supabase/schema.sql in your Supabase SQL editor.",
            )
        raise HTTPException(status_code=500, detail=f"Failed to update permissions: {err}")

    # Bust the affected member's stored-perms cache BEFORE re-resolving so
    # _member_permissions below reads fresh state and the returned
    # effective_permissions matches what the next list endpoint will see.
    if member_user_id:
        for k in [k for k in _PERMS_CACHE if k[0] == member_user_id]:
            _PERMS_CACHE.pop(k, None)

    out = updated.data[0] if updated.data else {"id": member_id, "permissions": cleaned}
    # Resolve effective permissions so the caller can refresh UI without a round-trip.
    if member_user_id:
        out["effective_permissions"] = _member_permissions(member_user_id, org)
    return out


# ── GET /api/org/invite/accept (PUBLIC) ───────────────────────────────────────

@app.get("/api/org/invite/accept")
@limiter.limit("30/hour")
async def org_invite_accept_info(request: Request, token: str):
    """
    PUBLIC — no auth required.
    Returns org_name, invited_email, invite_status for the invite token.
    Used by login.html to display the join confirmation card before sign-in.
    """
    db  = get_db()
    res = (
        db.table("org_members")
        .select("invited_email, invite_status, org_id")
        .eq("invite_token", token)
        .execute()
    )
    if not res.data:
        raise HTTPException(status_code=404, detail="Invite not found")

    member = res.data[0]
    org_res = db.table("organizations").select("name").eq("id", member["org_id"]).execute()
    org_name = org_res.data[0]["name"] if org_res.data else "Unknown"

    return {
        "org_name":      org_name,
        "invited_email": member["invited_email"],
        "invite_status": member["invite_status"],
    }


# ── POST /api/org/invite/accept ───────────────────────────────────────────────

@app.post("/api/org/invite/accept")
@limiter.limit("20/hour")
async def org_invite_accept(
    body: InviteAccept,
    request: Request,
    caller_id: str = Depends(get_current_user_id),
):
    """
    AUTHENTICATED. Accept an invite: validate token, verify the CALLER's email
    matches the invited address, mark as accepted.


    Called from dashboard.html after Supabase auth completes (login.html parks
    the token in localStorage), so a JWT is always available at this point.
    """
    db  = get_db()
    res = (
        db.table("org_members")
        .select("*")
        .eq("invite_token", body.token)
        .execute()
    )
    if not res.data:
        raise HTTPException(status_code=404, detail="Invite not found")

    member = res.data[0]
    if member["invite_status"] != "pending":
        raise HTTPException(status_code=409, detail=f"Invite is already {member['invite_status']}")

    # Verify the accepting user's email matches the invited email via Supabase admin API
    supabase_url = os.getenv("SUPABASE_URL", "")
    service_key  = os.getenv("SUPABASE_SERVICE_KEY", "")
    import httpx as _hx
    try:
        user_resp = await _hx.AsyncClient().get(
            f"{supabase_url}/auth/v1/admin/users/{caller_id}",
            headers={"apikey": service_key, "Authorization": f"Bearer {service_key}"},
            timeout=10.0,
        )
        user_data = user_resp.json()
        user_email = (user_data.get("email") or "").lower().strip()
    except Exception:
        raise HTTPException(status_code=502, detail="Could not verify user identity")

    if not user_email or user_email != member["invited_email"].lower():
        raise HTTPException(status_code=403, detail="Email does not match the invite")

    db.table("org_members").update({
        "invite_status": "accepted",
        "user_id":       caller_id,
        "accepted_at":   datetime.utcnow().isoformat(),
    }).eq("id", member["id"]).execute()

    # The accepting user just transitioned from "no org" → "member of <org>";
    # bust their _ORG_CACHE entry so their next list endpoint sees the new org
    # immediately rather than waiting up to 60s for natural TTL expiry.
    _invalidate_user_cache(caller_id)
    return {"accepted": True, "org_id": member["org_id"]}


# ── POST /api/org/invite/signup ───────────────────────────────────────────────

@app.post("/api/org/invite/signup")
@limiter.limit("10/hour")
async def org_invite_signup(body: InviteSignup, request: Request):
    """
    PUBLIC — Create an account for an invited user, bypassing email confirmation.
    Invited users already proved email ownership by clicking the invite link;
    a second confirmation email is unnecessary and creates friction.

    Flow:
      1. Validate invite token (must be pending)
      2. Verify submitted email matches the invited address
      3. Create Supabase user via admin API with email_confirm=True
      4. Mark invite as accepted with the new user's ID
      5. Sign in immediately and return the session
    """
    db = get_db()

    # 1. Validate invite
    res = db.table("org_members").select("*").eq("invite_token", body.token).execute()
    if not res.data:
        raise HTTPException(status_code=404, detail="Invite not found")

    member = res.data[0]
    if member["invite_status"] != "pending":
        raise HTTPException(status_code=409, detail=f"Invite is already {member['invite_status']}")

    # 2. Email must match invite
    if body.email.lower().strip() != member["invited_email"].lower().strip():
        raise HTTPException(
            status_code=403,
            detail="Email does not match the invite — use the same address the invite was sent to",
        )

    supabase_url = os.getenv("SUPABASE_URL", "")
    service_key  = os.getenv("SUPABASE_SERVICE_KEY", "")
    import httpx as _hx

    # 3. Create user via admin API — email_confirm=True skips confirmation email
    name     = (body.name or "").strip() or body.email.split("@")[0]
    initials = name[:2].upper()

    create_resp = await _hx.AsyncClient().post(
        f"{supabase_url}/auth/v1/admin/users",
        headers={"apikey": service_key, "Authorization": f"Bearer {service_key}"},
        json={
            "email":         body.email,
            "password":      body.password,
            "email_confirm": True,
            "user_metadata": {"name": name, "initials": initials},
        },
        timeout=15.0,
    )

    if create_resp.status_code not in (200, 201):
        err = create_resp.json()
        msg = err.get("message") or err.get("msg") or "Could not create account"
        raise HTTPException(status_code=400, detail=msg)

    new_user    = create_resp.json()
    new_user_id = new_user["id"]

    # 4. Mark invite as accepted
    db.table("org_members").update({
        "invite_status": "accepted",
        "user_id":       new_user_id,
        "accepted_at":   datetime.utcnow().isoformat(),
    }).eq("id", member["id"]).execute()

    # Bust the newly-created user's cache so the first request after sign-in
    # sees their org (the cache entry for new users is None from a prior call).
    _invalidate_user_cache(new_user_id)

    # 5. Sign in and return session so the frontend can redirect immediately
    signin_resp = await _hx.AsyncClient().post(
        f"{supabase_url}/auth/v1/token?grant_type=password",
        headers={"apikey": service_key, "Content-Type": "application/json"},
        json={"email": body.email, "password": body.password},
        timeout=15.0,
    )

    if signin_resp.status_code not in (200, 201):
        # Account created and invite accepted — user can sign in manually
        return {"created": True, "org_id": member["org_id"], "session": None}

    sd = signin_resp.json()
    return {
        "created": True,
        "org_id":  member["org_id"],
        "session": {
            "access_token": sd.get("access_token"),
            "user":         sd.get("user"),
        },
    }


# ── POST /api/org/subscription/checkout ──────────────────────────────────────

@app.post("/api/org/subscription/checkout")
@limiter.limit(GENERAL_LIMIT)
async def org_subscription_checkout(body: SubscriptionCheckout, request: Request, user_id: str = Depends(get_current_user_id)):
    """
    Owner-only. For paid plans: create a Stripe Checkout Session and return
    {checkout_url}. For the Free plan: skip Stripe entirely, activate the org
    on the free tier (1 seat, no trial, no Stripe subscription) and return
    {checkout_url: null, plan: "free"} so the client knows to refresh in place.
    """
    org = _get_org_for_user(user_id)
    if not org:
        raise HTTPException(status_code=404, detail="No organization found")
    if org["owner_user_id"] != user_id:
        raise HTTPException(status_code=403, detail="Only the owner can manage subscriptions")

    # Free plan — no Stripe round-trip. Activate the org directly.
    # Blocked once a paid subscription exists, so users can't accidentally
    # erase a paying plan with a checkbox; downgrades go through the Stripe
    # Customer Portal which fires the standard webhook flow.
    if body.plan == "free":
        if org.get("stripe_subscription_id"):
            raise HTTPException(
                status_code=400,
                detail="An active paid subscription is on file. Cancel it from the Stripe portal to switch to Free.",
            )
        db = get_db()
        db.table("organizations").update({
            "plan":                       "free",
            "stripe_subscription_status": "active",
            "trial_ends_at":              None,
            "member_cap":                 _org_member_cap("free"),
        }).eq("id", org["id"]).execute()
        _invalidate_org_cache(org["id"])
        return {"checkout_url": None, "plan": "free"}

    price_map = {
        "starter":  os.getenv("STRIPE_PRICE_STARTER", ""),
        "pro":      os.getenv("STRIPE_PRICE_PRO", ""),
        "business": os.getenv("STRIPE_PRICE_BUSINESS", ""),
    }
    price_id = price_map.get(body.plan, "")
    if not price_id:
        raise HTTPException(status_code=503, detail="Stripe subscription pricing is not configured")

    session_data: dict = {
        "mode":                                    "subscription",
        "line_items[0][price]":                    price_id,
        "line_items[0][quantity]":                 "1",
        "subscription_data[trial_period_days]":    "15",
        "subscription_data[metadata][org_id]":     org["id"],
        "metadata[org_id]":                        org["id"],
        "metadata[plan]":                          body.plan,
        # Card-on-file required even during trial. Without this, Stripe lets
        # users start a trial with no payment method, which lets them farm
        # free 15-day workspaces by canceling at the checkout screen.
        "payment_method_collection":               "always",
        "allow_promotion_codes":                   "true",
        "success_url":  "https://app.example.com/dashboard.html?sub=success",
        "cancel_url":   "https://app.example.com/dashboard.html?sub=canceled",
    }
    if org.get("stripe_customer_id"):
        session_data["customer"] = org["stripe_customer_id"]

    resp = await _stripe_billing("POST", "/checkout/sessions", session_data)
    if "error" in resp:
        raise HTTPException(status_code=502, detail=resp["error"].get("message", "Stripe error"))

    return {"checkout_url": resp.get("url")}


# ── POST /api/org/subscription/portal ────────────────────────────────────────

@app.post("/api/org/subscription/portal")
@limiter.limit(GENERAL_LIMIT)
async def org_subscription_portal(request: Request, user_id: str = Depends(get_current_user_id)):
    """Owner-only. Create a Stripe Customer Portal session. Returns {portal_url}."""
    org = _get_org_for_user(user_id)
    if not org:
        raise HTTPException(status_code=404, detail="No organization found")
    if org["owner_user_id"] != user_id:
        raise HTTPException(status_code=403, detail="Only the owner can manage billing")
    if not org.get("stripe_customer_id"):
        raise HTTPException(status_code=400, detail="No Stripe customer on file — complete checkout first")

    resp = await _stripe_billing("POST", "/billing_portal/sessions", {
        "customer":   org["stripe_customer_id"],
        "return_url": "https://app.example.com/dashboard.html",
    })
    if "error" in resp:
        raise HTTPException(status_code=502, detail=resp["error"].get("message", "Stripe error"))

    return {"portal_url": resp.get("url")}


# ── POST /api/org/subscription/webhook (PUBLIC) ───────────────────────────────

@app.post("/api/org/subscription/webhook")
@limiter.limit("60/minute")
async def org_subscription_webhook(request: Request):
    """
    PUBLIC — Stripe subscription webhook.
    Uses STRIPE_SUBSCRIPTION_WEBHOOK_SECRET (separate from STRIPE_PLATFORM_WEBHOOK_SECRET).
    """
    import stripe as _stripe
    import json   as _json

    payload = await request.body()
    sig     = request.headers.get("stripe-signature", "")
    webhook_secret = os.getenv("STRIPE_SUBSCRIPTION_WEBHOOK_SECRET", "")

    if not webhook_secret:
        logger.error("org_subscription_webhook: STRIPE_SUBSCRIPTION_WEBHOOK_SECRET not configured — rejecting request")
        raise HTTPException(status_code=503, detail="Webhook secret not configured")

    try:
        event = _stripe.Webhook.construct_event(payload, sig, webhook_secret)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid webhook signature")

    db = get_db()

    # Idempotency guard — Stripe retries for up to 3 days; without dedup a
    # retried checkout.session.completed re-applies the plan and resets trial.
    if _webhook_event_seen(db, event.get("id", ""), "stripe_subscription"):
        return {"received": True, "duplicate": True}

    evt_type  = event.get("type", "")
    obj       = event["data"]["object"]
    metadata  = obj.get("metadata") or {}

    if evt_type == "checkout.session.completed":
        org_id   = metadata.get("org_id", "")
        plan     = metadata.get("plan", "starter")
        cust_id  = obj.get("customer", "")
        sub_id   = obj.get("subscription", "")
        if org_id:
            db.table("organizations").update({
                "stripe_customer_id":         cust_id,
                "stripe_subscription_id":     sub_id,
                "stripe_subscription_status": "trialing",
                "plan":                       plan,
                "member_cap":                 _org_member_cap(plan),
            }).eq("id", org_id).execute()
            # Plan transitioned trial → starter/pro/business; bust cached org rows
            # so every member's next request sees the new plan / member_cap.
            _invalidate_org_cache(org_id)

    elif evt_type in ("customer.subscription.updated", "customer.subscription.created"):
        sub_id = obj.get("id", "")
        status = obj.get("status", "")
        # Map Stripe status → our status
        status_map = {
            "trialing": "trialing", "active": "active",
            "past_due": "past_due", "canceled": "canceled",
            "incomplete": "inactive", "incomplete_expired": "inactive",
            "unpaid": "past_due",
        }
        our_status = status_map.get(status, "inactive")
        # Resolve plan from price ID
        items = obj.get("items", {}).get("data", [])
        price_id = items[0]["price"]["id"] if items else ""
        plan = _plan_from_price_id(price_id)
        if sub_id:
            update_data: dict = {
                "stripe_subscription_status": our_status,
                "plan":                       plan,
                "member_cap":                 _org_member_cap(plan),
            }
            # Capture trial_end (epoch seconds) when present so the dashboard
            # can show an accurate countdown. Stripe sends this on the trialing
            # subscription; clear it once the trial converts to active billing.
            trial_end_ts = obj.get("trial_end")
            if trial_end_ts:
                try:
                    update_data["trial_ends_at"] = datetime.fromtimestamp(
                        int(trial_end_ts), tz=timezone.utc
                    ).isoformat()
                except Exception:
                    pass
            elif our_status == "active":
                update_data["trial_ends_at"] = None
            # Manage past_due_since grace timestamp. Only stamp it on the
            # first transition into past_due so Stripe's retry loop doesn't
            # reset the 7-day grace window. Clear it when payment recovers.
            if our_status == "past_due":
                existing = (
                    db.table("organizations")
                    .select("past_due_since")
                    .eq("stripe_subscription_id", sub_id)
                    .limit(1)
                    .execute()
                )
                rows = existing.data or []
                if not rows or not rows[0].get("past_due_since"):
                    update_data["past_due_since"] = datetime.now(timezone.utc).isoformat()
            elif our_status in ("active", "trialing"):
                update_data["past_due_since"] = None
            updated = db.table("organizations").update(update_data).eq("stripe_subscription_id", sub_id).execute()
            # Plan / status / trial change — bust cached org rows for every member.
            for r in (updated.data or []):
                _invalidate_org_cache(r.get("id", ""))

    elif evt_type == "customer.subscription.deleted":
        sub_id = obj.get("id", "")
        if sub_id:
            updated = db.table("organizations").update({
                "stripe_subscription_status": "canceled",
            }).eq("stripe_subscription_id", sub_id).execute()
            # Subscription canceled — paywall must kick in immediately, not after TTL.
            for r in (updated.data or []):
                _invalidate_org_cache(r.get("id", ""))

    elif evt_type == "invoice.payment_failed":
        cust_id = obj.get("customer", "")
        if cust_id:
            update_data: dict = {"stripe_subscription_status": "past_due"}
            existing = (
                db.table("organizations")
                .select("past_due_since")
                .eq("stripe_customer_id", cust_id)
                .limit(1)
                .execute()
            )
            rows = existing.data or []
            if not rows or not rows[0].get("past_due_since"):
                update_data["past_due_since"] = datetime.now(timezone.utc).isoformat()
            updated = db.table("organizations").update(update_data).eq("stripe_customer_id", cust_id).execute()
            # past_due status starts the dunning banner + grace clock immediately.
            for r in (updated.data or []):
                _invalidate_org_cache(r.get("id", ""))

    return {"received": True}


# ── GET /api/org/subscription/status ─────────────────────────────────────────

@app.get("/api/org/subscription/status")
@limiter.limit(GENERAL_LIMIT)
async def org_subscription_status(request: Request, user_id: str = Depends(get_current_user_id)):
    """
    Returns plan, status, trial info, member count/cap.
    Never exposes stripe_customer_id or stripe_subscription_id.
    """
    org = _get_org_for_user(user_id)
    if not org:
        return None

    db = get_db()
    members = (
        db.table("org_members")
        .select("id")
        .eq("org_id", org["id"])
        .eq("invite_status", "accepted")
        .execute()
    )
    member_count = len(members.data or [])

    days_remaining = None
    if org.get("trial_ends_at"):
        try:
            trial_end = datetime.fromisoformat(org["trial_ends_at"].replace("Z", "+00:00"))
            delta = trial_end - datetime.now(timezone.utc)
            days_remaining = max(0, delta.days)
        except Exception:
            pass

    # Surface past_due grace window so the frontend can render an accurate
    # "payment failed — please update your card" banner with a deadline.
    past_due_since       = org.get("past_due_since") or (org.get("updated_at") if org.get("stripe_subscription_status") == "past_due" else None)
    past_due_grace_active = _past_due_grace_active(org) if org.get("stripe_subscription_status") == "past_due" else False
    past_due_grace_ends_at = None
    if past_due_since:
        try:
            started = datetime.fromisoformat(str(past_due_since).replace("Z", "+00:00"))
            if started.tzinfo is None:
                started = started.replace(tzinfo=timezone.utc)
            past_due_grace_ends_at = (started + timedelta(days=GRACE_DAYS_PAST_DUE)).isoformat()
        except Exception:
            pass

    return {
        "plan":                       org["plan"],
        "stripe_subscription_status": org["stripe_subscription_status"],
        "trial_ends_at":              org["trial_ends_at"],
        "days_remaining_in_trial":    days_remaining,
        "member_count":               member_count,
        "member_cap":                 org["member_cap"],
        "past_due_since":             past_due_since,
        "past_due_grace_active":      past_due_grace_active,
        "past_due_grace_ends_at":     past_due_grace_ends_at,
    }
