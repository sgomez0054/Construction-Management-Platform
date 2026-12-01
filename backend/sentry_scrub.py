"""Keep provider keys out of what is sent to Sentry.

Sentry's httpx integration records an outgoing request's query string
(``http.query``) and URL in span data and in breadcrumbs, and both travel with
error events and sampled transactions. A key placed in a query string
would therefore be stored at Sentry. Send keys in headers; this module is the
backstop: every string in an event,
transaction or breadcrumb has ``key=`` style query values blanked, and any
mapping entry whose name is a key header is blanked whole.

Pure functions, no Sentry import, so tests can run them on recorded shapes.
"""
from __future__ import annotations

import re
from typing import Any

FILTERED = "[Filtered]"

# A query parameter that carries a credential: ?key=… / &api_key=… / &apikey=…
# and a bare query string such as Sentry's own ``http.query`` ("key=…"), which
# has no ? or & in front. The look-behind keeps "monkey=1" untouched.
_QUERY_KEY = re.compile(r"(?i)(?<![A-Za-z0-9_.\-])((?:key|api_key|apikey|access_token|token)=)[^&#\s\"']+")

# Mapping keys whose whole value is a credential (header names, any case).
_SECRET_NAMES = {
    "x-api-key",
    "x-user-resend-key",
    "authorization",
}

_MAX_DEPTH = 40


def scrub_text(value: str) -> str:
    """Blank credential query values inside one string."""
    if "=" not in value:
        return value
    return _QUERY_KEY.sub(lambda m: m.group(1) + FILTERED, value)


def scrub(obj: Any, _depth: int = 0) -> Any:
    """Return ``obj`` with credentials blanked. Dicts and lists are changed in
    place (Sentry hands the hook its own copy) and also returned."""
    if _depth > _MAX_DEPTH:
        return obj
    if isinstance(obj, str):
        return scrub_text(obj)
    if isinstance(obj, dict):
        for k in list(obj.keys()):
            v = obj[k]
            if isinstance(k, str) and k.lower() in _SECRET_NAMES and v not in (None, ""):
                obj[k] = FILTERED
            else:
                obj[k] = scrub(v, _depth + 1)
        return obj
    if isinstance(obj, list):
        for i, v in enumerate(obj):
            obj[i] = scrub(v, _depth + 1)
        return obj
    if isinstance(obj, tuple):
        return tuple(scrub(v, _depth + 1) for v in obj)
    return obj


def before_send(event: dict, hint: Any = None) -> dict:
    """``before_send`` / ``before_send_transaction`` hook."""
    return scrub(event)


def before_breadcrumb(crumb: dict, hint: Any = None) -> dict:
    """``before_breadcrumb`` hook."""
    return scrub(crumb)
