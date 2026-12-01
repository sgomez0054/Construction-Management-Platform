"""
Supabase client — server-side (uses SERVICE_ROLE key, bypasses RLS).
RLS is still the security layer; the service key is only used server-side
so we can write on behalf of authenticated users after validating their JWT.
"""

import os
from supabase import create_client, Client

_client: Client | None = None


def get_db() -> Client:
    global _client
    if _client is None:
        url = str(os.getenv("SUPABASE_URL") or "")
        key = str(os.getenv("SUPABASE_SERVICE_KEY") or "")
        if not url or not key:
            raise RuntimeError(
                "SUPABASE_URL and SUPABASE_SERVICE_KEY must be set in .env"
            )
        _client = create_client(url, key)
    return _client
