"""
JWT authentication via Supabase.

Supports ES256 (newer Supabase projects that use asymmetric signing)
and HS256 (legacy projects that use the JWT secret).

Every protected route calls get_current_user_id() as a FastAPI dependency.
It validates the Bearer token and returns the user's UUID.

Uses PyJWT instead of python-jose — PyJWT is actively maintained and does
not bring in the ecdsa package (CVE-2024-23342).
"""

import os
import time
import json
import base64
import httpx
import jwt
from fastapi import Header, HTTPException, status

SUPABASE_URL        = str(os.getenv("SUPABASE_URL", ""))
SUPABASE_JWT_SECRET = str(os.getenv("SUPABASE_JWT_SECRET", ""))

JWKS_TTL_SECONDS    = 86_400          # 24 hours
_jwks_cache: list | None = None
_jwks_fetched_at: float  = 0.0


def _decode_jwt_header(token: str) -> dict:
    """Decode the JWT header without verifying the signature.

    Raises jwt.DecodeError (a PyJWTError) on any malformed input so the
    caller's `except jwt.PyJWTError` maps it to 401 — a garbage token must
    never surface as a 500.
    """
    try:
        header_b64 = token.split(".")[0]
        # Restore base64 padding
        padding = 4 - len(header_b64) % 4
        if padding != 4:
            header_b64 += "=" * padding
        header = json.loads(base64.urlsafe_b64decode(header_b64))
    except (ValueError, TypeError) as exc:  # binascii.Error is a ValueError
        raise jwt.DecodeError(f"Malformed JWT header: {exc}") from exc
    if not isinstance(header, dict):
        raise jwt.DecodeError("Malformed JWT header: not a JSON object")
    return header


async def _fetch_jwks() -> list:
    """
    Fetch Supabase's public JWKS and cache it with a 24-hour TTL.
    After TTL expires the keys are re-fetched so key rotations propagate.
    On network failure the stale cache is returned so a transient Supabase
    outage does not lock out all users. A hard timeout of 8 s prevents the
    Railway proxy from converting a slow JWKS fetch into a 502.
    """
    global _jwks_cache, _jwks_fetched_at
    now = time.monotonic()
    if _jwks_cache and (now - _jwks_fetched_at) < JWKS_TTL_SECONDS:
        return _jwks_cache
    url = f"{SUPABASE_URL}/auth/v1/.well-known/jwks.json"
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(url, timeout=8.0)
            resp.raise_for_status()
        _jwks_cache = resp.json().get("keys", [])
        _jwks_fetched_at = now
    except Exception as exc:
        import logging as _log
        _log.getLogger("cmp.auth").warning(
            "JWKS fetch failed (%s: %s) — %s",
            type(exc).__name__, exc,
            "using stale cache" if _jwks_cache else "no cache available",
        )
        if not _jwks_cache:
            raise
    return _jwks_cache


def _public_key_from_jwk(jwk: dict):
    """
    Convert a JWK dict to a public key object for PyJWT.
    Supports EC (ES256) and RSA (RS256) key types.
    Imports are deferred so a missing cryptography extra does not crash startup.
    """
    from jwt.algorithms import ECAlgorithm, RSAAlgorithm  # requires PyJWT[cryptography]
    kty = jwk.get("kty", "")
    if kty == "EC":
        return ECAlgorithm.from_jwk(json.dumps(jwk))
    if kty == "RSA":
        return RSAAlgorithm.from_jwk(json.dumps(jwk))
    raise ValueError(f"Unsupported JWK key type: {kty!r}")


async def get_current_user_id(authorization: str = Header(...)) -> str:
    """
    Extract and validate the Supabase JWT from the Authorization header.
    Returns the user's UUID (sub claim) on success.
    Raises HTTP 401 on failure.

    Algorithm detection:
      - ES256 / RS256 → verify with Supabase's public key via JWKS endpoint
      - HS256          → verify with SUPABASE_JWT_SECRET (legacy projects)
    """
    if not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Bearer token",
        )
    token = authorization.removeprefix("Bearer ").strip()

    try:
        header = _decode_jwt_header(token)
        alg = header.get("alg", "HS256")
        kid = header.get("kid")

        if alg == "HS256":
            # Legacy symmetric-key verification
            if not SUPABASE_JWT_SECRET:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="SUPABASE_JWT_SECRET not configured",
                )
            payload = jwt.decode(
                token,
                SUPABASE_JWT_SECRET,
                algorithms=["HS256"],
                options={"verify_aud": False},
            )
        else:
            # ES256 / RS256 — use Supabase's public JWKS
            jwks = await _fetch_jwks()
            # Require an exact kid match — do not fall back to jwks[0], as that
            # can silently verify a token with the wrong key during key rotation.
            jwk = next((k for k in jwks if k.get("kid") == kid), None)
            if not jwk:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="No matching key found in Supabase JWKS",
                )
            public_key = _public_key_from_jwk(jwk)
            payload = jwt.decode(
                token,
                public_key,
                algorithms=[alg],
                options={"verify_aud": False},
            )

        user_id: str = payload.get("sub")
        if not user_id:
            raise HTTPException(status_code=401, detail="Token missing sub claim")
        return user_id

    except jwt.PyJWTError as exc:
        import logging as _log
        _log.getLogger("cmp.auth").info(
            "JWT rejected (%s): %s", type(exc).__name__, exc,
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
        ) from exc
