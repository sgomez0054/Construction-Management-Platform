"""
Route-level security tests for main.py — the first tests that exercise the
FastAPI app itself rather than the helper modules.


No network, no Supabase: get_db() is monkeypatched with FakeDB and the
org/permission dependencies are overridden per-test. Dummy Supabase env vars
are set before importing main (same trick as the CI boot smoke test).
"""

import os

os.environ.setdefault("SUPABASE_URL", "https://dummy.supabase.co")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "dummy-test-key")

import jwt as pyjwt
import pytest
from datetime import datetime, timedelta, timezone
from fastapi.testclient import TestClient

import auth
import main
import models


USER_A = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"   # the caller in most tests
USER_B = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"   # a different tenant
ORG_ID = "cccccccc-cccc-cccc-cccc-cccccccccccc"

JWT_SECRET = "test-hs256-secret"


# ── Fake Supabase client ───────────────────────────────────────────────────────

class _FakeResult:
    def __init__(self, data):
        self.data = data


class _FakeQuery:
    """
    Emulates the supabase-py fluent query builder for the chains main.py uses.
    select paths filter the seeded rows; upsert/update paths record writes.
    Unknown chained methods are accepted and ignored so incidental filters
    (.order, .limit, .or_, .range, ...) don't break the fake.
    """

    def __init__(self, db, table):
        self._db = db
        self._table = table
        self._op = "select"
        self._id_in = None
        self._eq = {}
        self._neq = {}
        self._cols = None
        self._payload = None

    def __getattr__(self, name):
        def _chain(*args, **kwargs):
            if name == "upsert":
                self._op = "upsert"
                self._payload = args[0] if args else None
            elif name == "insert":
                self._op = "insert"
                self._payload = args[0] if args else None
            elif name == "update":
                self._op = "update"
                self._payload = args[0] if args else None
            elif name == "delete":
                self._op = "delete"
            elif name == "in_" and args and args[0] == "id":
                self._id_in = set(str(v) for v in args[1])
            elif name == "eq" and len(args) == 2:
                self._eq[args[0]] = args[1]
            elif name == "neq" and len(args) == 2:
                self._neq[args[0]] = args[1]
            elif name == "select" and args and isinstance(args[0], str):
                self._cols = [c.strip() for c in args[0].split(",") if c.strip()]
            return self
        return _chain

    def execute(self):
        rows = self._db.rows.get(self._table, [])
        if self._op == "upsert":
            recorded = self._payload if isinstance(self._payload, list) else [self._payload]
            self._db.upserts.setdefault(self._table, []).extend(recorded)
            return _FakeResult(recorded)
        if self._op == "insert":
            recorded = self._payload if isinstance(self._payload, list) else [self._payload]
            # Emulate ON CONFLICT DO NOTHING for tables given a PK in db.pk.
            # Without this every insert "succeeds" and _webhook_event_seen can
            # never report a duplicate, which would make an idempotency test
            # pass vacuously.
            pk = self._db.pk.get(self._table)
            if pk:
                seen = {str(r.get(pk)) for r in self._db.inserts.get(self._table, [])}
                recorded = [r for r in recorded if str(r.get(pk)) not in seen]
            self._db.inserts.setdefault(self._table, []).extend(recorded)
            return _FakeResult(recorded)
        if self._op == "update":
            self._db.updates.setdefault(self._table, []).append((self._eq, self._payload))
            return _FakeResult([self._payload])
        if self._op == "delete":
            # Record deletes so a test can prove one happened (before this the
            # op was swallowed and a delete looked identical to a select).
            hit = [r for r in rows if all(r.get(c) == v for c, v in self._eq.items())]
            self._db.deletes.setdefault(self._table, []).append(dict(self._eq))
            return _FakeResult(list(hit))
        out = rows
        if self._id_in is not None:
            out = [r for r in out if str(r.get("id")) in self._id_in]
        def _val(r, col):
            # `data->>key` filters on a key inside a JSONB column, as PostgREST does.
            if "->>" in col:
                base, key = col.split("->>", 1)
                b = r.get(base)
                return b.get(key) if isinstance(b, dict) else None
            return r.get(col)
        for col, val in self._eq.items():
            out = [r for r in out if _val(r, col) == val]
        for col, val in self._neq.items():
            out = [r for r in out if r.get(col) != val]
        # Opt-in (db.project_selects): return only the selected columns, as
        # PostgREST does. Off by default so older tests that seed partial rows
        # and read other keys keep working; on, a select that forgets a column
        # the code then reads (e.g. `data`) fails the test instead of passing
        # because the fake handed back the whole seeded row.
        if self._db.project_selects and self._cols and "*" not in self._cols:
            # `data->key` comes back under `key`, as PostgREST names it.
            def _col(r, c):
                if "->" in c:
                    base, key = c.split("->", 1)
                    return key.lstrip(">"), (r.get(base) or {}).get(key.lstrip(">")) if isinstance(r.get(base), dict) else None
                return c, r.get(c)
            out = [dict(_col(r, c) for c in self._cols) for r in out]
        return _FakeResult(list(out))


class FakeDB:
    def __init__(self, rows=None):
        self.rows = rows or {}        # table -> seeded select results
        self.upserts = {}             # table -> rows passed to upsert()
        self.updates = {}             # table -> (filters, payload) passed to update()
        self.inserts = {}             # table -> rows passed to insert()
        self.pk = {}                  # table -> column enforced unique on insert
        self.deletes = {}             # table -> eq-filters passed to delete()
        self.project_selects = False  # True: selects return only the named columns

    def table(self, name):
        return _FakeQuery(self, name)


# ── Fixtures ───────────────────────────────────────────────────────────────────

@pytest.fixture()
def client():
    return TestClient(main.app)


@pytest.fixture()
def fake_db(monkeypatch):
    db = FakeDB()
    monkeypatch.setattr(main, "get_db", lambda: db)
    return db


@pytest.fixture()
def as_user_a(monkeypatch):
    """Authenticate every request as USER_A with no org; silence broadcasts."""
    main.app.dependency_overrides[auth.get_current_user_id] = lambda: USER_A
    main.app.dependency_overrides[main.get_caller_org] = lambda: None
    main.app.dependency_overrides[main.get_caller_permissions] = lambda: main._all_true_permissions()
    monkeypatch.setattr(main, "_broadcast_org_changes", lambda *a, **k: None)
    monkeypatch.setattr(main, "_broadcast_org_change", lambda *a, **k: None)
    yield
    main.app.dependency_overrides.clear()


def _use_org(org):
    main.app.dependency_overrides[main.get_caller_org] = lambda: org


# ── Auth dependency ───────────────────────────────────────────────────────────

class TestAuth:
    def test_missing_authorization_header_is_rejected(self, client):
        r = client.get("/api/requests")
        assert r.status_code in (401, 403, 422)

    def test_non_bearer_authorization_is_401(self, client):
        r = client.get("/api/requests", headers={"Authorization": "Basic abc123"})
        assert r.status_code == 401

    def test_garbage_token_is_401(self, client):
        r = client.get("/api/requests", headers={"Authorization": "Bearer not-a-jwt"})
        assert r.status_code == 401

    def test_forged_hs256_token_is_401(self, client, monkeypatch):
        monkeypatch.setattr(auth, "SUPABASE_JWT_SECRET", JWT_SECRET)
        forged = pyjwt.encode({"sub": USER_A}, "wrong-secret", algorithm="HS256")
        r = client.get("/api/requests", headers={"Authorization": f"Bearer {forged}"})
        assert r.status_code == 401

    def test_hs256_token_without_sub_is_401(self, client, monkeypatch):
        monkeypatch.setattr(auth, "SUPABASE_JWT_SECRET", JWT_SECRET)
        token = pyjwt.encode({"role": "authenticated"}, JWT_SECRET, algorithm="HS256")
        r = client.get("/api/requests", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 401

    def test_valid_hs256_token_passes_auth(self, client, monkeypatch, fake_db):
        monkeypatch.setattr(auth, "SUPABASE_JWT_SECRET", JWT_SECRET)
        token = pyjwt.encode({"sub": USER_A}, JWT_SECRET, algorithm="HS256")
        r = client.get("/api/requests", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200
        assert r.json() == []

    def test_es256_token_with_unknown_kid_is_401(self, client, monkeypatch):
        """Key-rotation hardening: no JWKS match must reject, not fall back."""
        async def _fake_jwks():
            return [{"kid": "some-other-kid", "kty": "EC"}]
        monkeypatch.setattr(auth, "_fetch_jwks", _fake_jwks)
        # Unsigned token with an ES256 header — rejection must happen at kid
        # lookup, before any signature check.
        header = {"alg": "ES256", "kid": "unknown-kid", "typ": "JWT"}
        body = {"sub": USER_A}
        import base64, json
        def b64(d):
            return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
        token = f"{b64(header)}.{b64(body)}.AAAA"
        r = client.get("/api/requests", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 401


class TestBulkSyncOwnership:
    def test_cross_tenant_record_is_rejected_not_overwritten(self, client, fake_db, as_user_a):
        fake_db.rows["invoices"] = [{"id": "inv_hijack", "user_id": USER_B, "org_id": None}]
        r = client.post("/api/sync", json={"invoices": [{"id": "inv_hijack", "status": "draft"}]})
        assert r.status_code == 200
        body = r.json()
        assert fake_db.upserts.get("invoices") is None          # nothing written
        assert body["synced"].get("invoices", 0) == 0
        assert any(rej["id"] == "inv_hijack" for rej in body["rejected"])

    def test_own_record_upserts_normally(self, client, fake_db, as_user_a):
        fake_db.rows["invoices"] = [{"id": "inv_mine", "user_id": USER_A, "org_id": None}]
        r = client.post("/api/sync", json={"invoices": [{"id": "inv_mine", "status": "sent"}]})
        assert r.status_code == 200
        written = fake_db.upserts["invoices"]
        assert len(written) == 1
        assert written[0]["user_id"] == USER_A

    def test_org_member_edit_preserves_original_owner(self, client, fake_db, as_user_a):
        _use_org({"id": ORG_ID, "owner_user_id": USER_A, "plan": "pro",
                  "stripe_subscription_status": "active"})
        fake_db.rows["invoices"] = [{"id": "inv_team", "user_id": USER_B, "org_id": ORG_ID}]
        r = client.post("/api/sync", json={"invoices": [{"id": "inv_team", "status": "paid"}]})
        assert r.status_code == 200
        written = fake_db.upserts["invoices"]
        assert len(written) == 1
        assert written[0]["user_id"] == USER_B                  # original owner kept
        assert written[0]["org_id"] == ORG_ID

    def test_new_record_is_stamped_to_caller(self, client, fake_db, as_user_a):
        r = client.post("/api/sync", json={"invoices": [{"id": "inv_new", "status": "draft"}]})
        assert r.status_code == 200
        written = fake_db.upserts["invoices"]
        assert len(written) == 1
        assert written[0]["user_id"] == USER_A

    def test_malformed_ids_are_dropped(self, client, fake_db, as_user_a):
        r = client.post("/api/sync", json={"invoices": [
            {"id": "bad id; DROP TABLE", "status": "draft"},
            {"id": "", "status": "draft"},
        ]})
        assert r.status_code == 200
        assert fake_db.upserts.get("invoices") is None


# ── Plan gates (_simple_router) ───────────────────────────────────────────────

def _crw(rid, owner=USER_A, org=ORG_ID, **data):
    """A stored crew-table row. Kind comes from data.subType (see _CrewAccess)."""
    d = {"id": rid, "name": rid}
    d.update(data)
    return {"id": rid, "user_id": owner, "org_id": org, "data": d}


SUB = {"subType": "subcontractor"}
CFG_ID = f"CRWCFG-{ORG_ID}"            # company payroll config (OT rule)
PAY_ID = f"CRWPAY-{ORG_ID}-2026-W44"   # one week's payroll approval


def _ids(resp):
    assert resp.status_code == 200, resp.text
    return [x["id"] for x in resp.json()]


@pytest.fixture()
def limiter_off():
    """These tests hit /api/crew far more than 120 times a minute between them
    (the in-memory limiter outlives a test). Same switch as test_ai_chat_routes;
    restored afterwards. (The limits used to stack 11x on one shared handler
    name — fixed; see TestSimpleRouterRateLimits.)"""
    was = main.limiter.enabled
    main.limiter.enabled = False
    yield
    main.limiter.enabled = was


@pytest.mark.usefixtures("limiter_off")
class TestPlanGates:
    def test_crew_starter_plan_returns_only_sub_rows(self, client, fake_db, as_user_a):
        """Was a 402. Subcontractors are on every plan (audit H3: a Starter org's
        subs saved but never loaded back); crew members and payroll docs stay
        Pro/Business — withheld even when they are the caller's own rows."""
        _use_org({"id": ORG_ID, "owner_user_id": USER_A, "plan": "starter",
                  "stripe_subscription_status": "active"})
        fake_db.rows["crew"] = [_crw("CRW-1"), _crw("SUB-1", **SUB),
                                _crw(CFG_ID, subType="payroll_config")]
        assert _ids(client.get("/api/crew")) == ["SUB-1"]
        assert _ids(client.get("/api/crew?include=payroll")) == ["SUB-1"]

    def test_crew_lapsed_subscription_returns_only_sub_rows(self, client, fake_db, as_user_a):
        _use_org({"id": ORG_ID, "owner_user_id": USER_A, "plan": "pro",
                  "stripe_subscription_status": "canceled"})
        fake_db.rows["crew"] = [_crw("CRW-1"), _crw("SUB-1", **SUB)]
        assert _ids(client.get("/api/crew")) == ["SUB-1"]

    def test_crew_pro_plan_passes(self, client, fake_db, as_user_a):
        _use_org({"id": ORG_ID, "owner_user_id": USER_A, "plan": "pro",
                  "stripe_subscription_status": "active"})
        r = client.get("/api/crew")
        assert r.status_code == 200
        assert r.json() == []

    def test_no_org_passes_through(self, client, fake_db, as_user_a):
        """Graceful degradation: solo users are never blocked by plan gates."""
        r = client.get("/api/crew")
        assert r.status_code == 200


# ── Crew table: per-kind access (crew member / subcontractor / payroll) ───────
# One table, three kinds of row told apart by data.subType, each with its own
# permission domain and plan rule (_CrewAccess / _CrewRowPolicy in main.py).
# Roles and permissions here are resolved by the REAL _resolve_caller_role /
# _member_permissions from a seeded org_members row — _can_access is not
# patched — and FakeDB projects selects, so a lookup that forgets to fetch
# `data` makes the stored kind invisible and the tests fail.

class TestCrewRowKinds:
    PRO          = {"id": ORG_ID, "owner_user_id": USER_B, "plan": "pro",     "stripe_subscription_status": "active"}
    MINE_PRO     = {"id": ORG_ID, "owner_user_id": USER_A, "plan": "pro",     "stripe_subscription_status": "active"}
    MINE_STARTER = {"id": ORG_ID, "owner_user_id": USER_A, "plan": "starter", "stripe_subscription_status": "active"}
    PAYROLL_ROLE_REASON = "Only the owner or an Ops Manager can approve payroll or change the overtime rule"

    @pytest.fixture(autouse=True)
    def _fresh(self, fake_db, limiter_off):
        fake_db.project_selects = True
        main._ROLE_CACHE.clear()
        main._PERMS_CACHE.clear()
        yield
        main._ROLE_CACHE.clear()
        main._PERMS_CACHE.clear()

    def _join(self, fake_db, org, role, permissions=None):
        """USER_A is an accepted member of `org` (owned by USER_B) as `role`."""
        _use_org(org)
        main.app.dependency_overrides.pop(main.get_caller_permissions, None)
        fake_db.rows["org_members"] = [{"org_id": org["id"], "user_id": USER_A, "invite_status": "accepted",
                                        "role": role, "permissions": permissions or {}}]

    def _sync(self, client, *records):
        r = client.post("/api/sync", json={"crew": list(records)})
        assert r.status_code == 200, r.text
        return r.json()

    def _saved(self, fake_db):
        return [row["id"] for row in fake_db.upserts.get("crew", [])]

    def _capture_broadcasts(self, monkeypatch):
        sent = []
        monkeypatch.setattr(main, "_broadcast_org_changes", lambda org_id, changes, by: sent.extend(changes))
        return sent

    # ── GET /api/crew ──

    def test_pro_org_returns_every_kind_and_payroll_only_on_request(self, client, fake_db, as_user_a):
        _use_org(self.MINE_PRO)
        fake_db.rows["crew"] = [_crw("CRW-1"), _crw("SUB-1", **SUB),
                                _crw(CFG_ID, subType="payroll_config"), _crw(PAY_ID, subType="payroll_period")]
        # Without the param an older dashboard would render payroll docs as nameless crew members.
        assert _ids(client.get("/api/crew")) == ["CRW-1", "SUB-1"]
        assert _ids(client.get("/api/crew?include=payroll")) == ["CRW-1", "SUB-1", CFG_ID, PAY_ID]

    def test_no_org_returns_every_own_kind(self, client, fake_db, as_user_a):
        cfg = f"CRWCFG-{USER_A}"
        fake_db.rows["crew"] = [_crw("CRW-1", org=None), _crw("SUB-1", org=None, **SUB),
                                _crw(cfg, org=None, subType="payroll_config")]
        assert _ids(client.get("/api/crew")) == ["CRW-1", "SUB-1"]
        assert _ids(client.get("/api/crew?include=payroll")) == ["CRW-1", "SUB-1", cfg]

    def _teammate_rows(self, fake_db):
        fake_db.rows["crew"] = [_crw("CRW-T", owner=USER_B), _crw("SUB-T", owner=USER_B, **SUB),
                                _crw(PAY_ID, owner=USER_B, subType="payroll_period")]

    def test_teammate_subs_need_subcontractors_view(self, client, fake_db, as_user_a):
        self._join(fake_db, self.PRO, "coord", {"subcontractors": {"view": True}})
        self._teammate_rows(fake_db)
        assert _ids(client.get("/api/crew?include=payroll")) == ["SUB-T"]

    def test_teammate_crew_and_payroll_need_crew_management_view(self, client, fake_db, as_user_a):
        self._join(fake_db, self.PRO, "coord", {"crew_management": {"view": True}})
        self._teammate_rows(fake_db)
        assert _ids(client.get("/api/crew?include=payroll")) == ["CRW-T", PAY_ID]

    def test_member_with_neither_view_sees_only_own_rows(self, client, fake_db, as_user_a):
        self._join(fake_db, self.PRO, "coord")
        self._teammate_rows(fake_db)
        fake_db.rows["crew"].append(_crw("CRW-MINE"))
        assert _ids(client.get("/api/crew?include=payroll")) == ["CRW-MINE"]

    # ── POST /api/sync, crew key: gated per record ──

    def test_pm_saves_a_sub_and_only_the_crew_record_is_refused(self, client, fake_db, as_user_a):
        """audit H4. pm = subcontractors edit + crew_management view only."""
        self._join(fake_db, self.PRO, "pm")
        body = self._sync(client, {"id": "SUB-1", "name": "Acme", **SUB}, {"id": "CRW-1", "name": "Ben"})
        assert self._saved(fake_db) == ["SUB-1"]
        assert body["synced"]["crew"] == 1
        assert body["rejected"] == [{"entity": "crew", "id": "CRW-1",
                                     "reason": "You don't have permission to edit crew management"}]

    def test_retyping_a_crew_row_as_a_sub_is_refused(self, client, fake_db, as_user_a):
        self._join(fake_db, self.PRO, "pm")
        fake_db.rows["crew"] = [_crw("CRW-1", owner=USER_B)]
        body = self._sync(client, {"id": "CRW-1", "name": "Ben", **SUB})
        assert self._saved(fake_db) == []
        assert [(x["id"], x["reason"]) for x in body["rejected"]] == [
            ("CRW-1", "You don't have permission to edit crew management")]

    def test_stored_sub_saved_back_without_subtype_needs_subcontractors_edit(self, client, fake_db, as_user_a):
        """The STORED kind counts even when the incoming copy hides it."""
        self._join(fake_db, self.PRO, "super", {"crew_management": {"edit": True}})
        fake_db.rows["crew"] = [_crw("SUB-1", owner=USER_B, **SUB)]
        body = self._sync(client, {"id": "SUB-1", "name": "Acme"})
        assert self._saved(fake_db) == []
        assert [x["reason"] for x in body["rejected"]] == ["You don't have permission to edit subcontractors"]

    def test_starter_org_saves_subs_and_refuses_crew_members(self, client, fake_db, as_user_a):
        _use_org(self.MINE_STARTER)
        body = self._sync(client, {"id": "SUB-1", **SUB}, {"id": "CRW-1"},
                          {"id": CFG_ID, "subType": "payroll_config"})
        assert self._saved(fake_db) == ["SUB-1"]
        assert [x["id"] for x in body["rejected"]] == ["CRW-1", CFG_ID]
        assert {x["reason"] for x in body["rejected"]} == {"Upgrade required — plan does not include this feature"}

    @pytest.mark.parametrize("role, allowed", [("pm", False), ("super", False), ("ops", True), ("admin", True)])
    def test_payroll_doc_needs_owner_or_ops_even_with_crew_edit(self, client, fake_db, as_user_a, role, allowed):
        self._join(fake_db, self.PRO, role, {"crew_management": {"view": True, "edit": True}})
        body = self._sync(client, {"id": PAY_ID, "subType": "payroll_period", "status": "approved"})
        if allowed:   # 'admin' is the legacy spelling of ops
            assert self._saved(fake_db) == [PAY_ID] and body["rejected"] == []
        else:
            assert self._saved(fake_db) == []
            assert body["rejected"] == [{"entity": "crew", "id": PAY_ID, "reason": self.PAYROLL_ROLE_REASON}]

    def test_org_owner_writes_payroll_docs(self, client, fake_db, as_user_a):
        _use_org(self.MINE_PRO)
        body = self._sync(client, {"id": CFG_ID, "subType": "payroll_config", "otRule": "california"},
                          {"id": PAY_ID, "subType": "payroll_period", "status": "approved"})
        assert self._saved(fake_db) == [CFG_ID, PAY_ID] and body["rejected"] == []

    def test_payroll_id_is_payroll_whatever_its_subtype_says(self, client, fake_db, as_user_a):
        self._join(fake_db, self.PRO, "pm", {"crew_management": {"edit": True}})
        body = self._sync(client, {"id": CFG_ID, "name": "not payroll, honest"})
        assert self._saved(fake_db) == []
        assert body["rejected"][0]["reason"] == self.PAYROLL_ROLE_REASON

    def test_another_companys_payroll_id_cannot_be_claimed(self, client, fake_db, as_user_a):
        """Ids are a global primary key: pre-creating CRWCFG-<their org> would lock
        """
        _use_org(self.MINE_PRO)
        other = "dddddddd-dddd-dddd-dddd-dddddddddddd"
        body = self._sync(client, {"id": f"CRWCFG-{other}", "subType": "payroll_config"},
                          {"id": f"CRWPAY-{other}-2026-W44", "subType": "payroll_period"})
        assert self._saved(fake_db) == []
        assert len(body["rejected"]) == 2

    def test_org_less_user_writes_every_kind(self, client, fake_db, as_user_a):
        cfg = f"CRWCFG-{USER_A}"
        body = self._sync(client, {"id": "CRW-1"}, {"id": "SUB-1", **SUB}, {"id": cfg, "subType": "payroll_config"})
        assert self._saved(fake_db) == ["CRW-1", "SUB-1", cfg] and body["rejected"] == []

    def test_refused_records_are_not_broadcast(self, client, fake_db, as_user_a, monkeypatch):
        sent = self._capture_broadcasts(monkeypatch)
        self._join(fake_db, self.PRO, "pm")
        self._sync(client, {"id": "SUB-1", **SUB}, {"id": "CRW-1"})
        assert [(e, op, [r["id"] for r in recs]) for e, op, recs in sent] == [("crew", "upsert", ["SUB-1"])]

    def test_payroll_docs_broadcast_as_their_own_entity(self, client, fake_db, as_user_a, monkeypatch):
        sent = self._capture_broadcasts(monkeypatch)
        _use_org(self.MINE_PRO)
        self._sync(client, {"id": "CRW-1"}, {"id": PAY_ID, "subType": "payroll_period"})
        assert sorted((e, [r["id"] for r in recs]) for e, _op, recs in sent) == [
            ("crew", ["CRW-1"]), ("crew_payroll", [PAY_ID])]

    # ── DELETE /api/crew/{id}: decided by the STORED row's kind ──

    def test_sub_delete_on_starter_org_succeeds(self, client, fake_db, as_user_a):
        _use_org(self.MINE_STARTER)
        fake_db.rows["crew"] = [_crw("SUB-1", **SUB)]
        assert client.delete("/api/crew/SUB-1").status_code == 200
        assert fake_db.deletes.get("crew") == [{"id": "SUB-1"}]

    def test_crew_member_delete_on_starter_org_is_402(self, client, fake_db, as_user_a):
        _use_org(self.MINE_STARTER)
        fake_db.rows["crew"] = [_crw("CRW-1")]
        assert client.delete("/api/crew/CRW-1").status_code == 402
        assert "crew" not in fake_db.deletes

    def test_member_without_domain_edit_cannot_delete_even_their_own_row(self, client, fake_db, as_user_a):
        """Before: crew_management has no 'delete' action, so _delete_org_aware
        checked nothing and any member could delete any crew/sub row."""
        self._join(fake_db, self.PRO, "pm")              # crew_management view only
        fake_db.rows["crew"] = [_crw("CRW-1"), _crw("CRW-T", owner=USER_B)]
        assert client.delete("/api/crew/CRW-1").status_code == 403
        assert client.delete("/api/crew/CRW-T").status_code == 403
        assert "crew" not in fake_db.deletes

    def test_subcontractors_edit_deletes_a_teammates_sub(self, client, fake_db, as_user_a):
        self._join(fake_db, self.PRO, "pm")
        fake_db.rows["crew"] = [_crw("SUB-T", owner=USER_B, **SUB)]
        assert client.delete("/api/crew/SUB-T").status_code == 200
        assert fake_db.deletes.get("crew") == [{"id": "SUB-T"}]

    def test_crew_role_cannot_delete_a_sub(self, client, fake_db, as_user_a):
        self._join(fake_db, self.PRO, "crew")
        fake_db.rows["crew"] = [_crw("SUB-T", owner=USER_B, **SUB)]
        assert client.delete("/api/crew/SUB-T").status_code == 403

    @pytest.mark.parametrize("role, status", [("pm", 403), ("ops", 200)])
    def test_payroll_delete_needs_owner_or_ops(self, client, fake_db, as_user_a, role, status):
        self._join(fake_db, self.PRO, role, {"crew_management": {"view": True, "edit": True}})
        fake_db.rows["crew"] = [_crw(PAY_ID, owner=USER_B, subType="payroll_period")]
        r = client.delete(f"/api/crew/{PAY_ID}")
        assert r.status_code == status
        assert (fake_db.deletes.get("crew") == [{"id": PAY_ID}]) is (status == 200)

    def test_delete_missing_is_404_and_cross_tenant_is_403(self, client, fake_db, as_user_a):
        _use_org(self.MINE_PRO)
        fake_db.rows["crew"] = [_crw("CRW-X", owner=USER_B, org="another-org")]
        assert client.delete("/api/crew/NOPE").status_code == 404
        assert client.delete("/api/crew/CRW-X").status_code == 403
        assert "crew" not in fake_db.deletes

    def test_delete_broadcast_names_the_stored_kind(self, client, fake_db, as_user_a, monkeypatch):
        sent = []
        monkeypatch.setattr(main, "_broadcast_org_change", lambda org_id, ent, op, recs, by: sent.append((ent, op)))
        _use_org(self.MINE_PRO)
        fake_db.rows["crew"] = [_crw("SUB-1", **SUB), _crw(PAY_ID, subType="payroll_period")]
        client.delete("/api/crew/SUB-1")
        client.delete(f"/api/crew/{PAY_ID}")
        assert sent == [("crew", "delete"), ("crew_payroll", "delete")]

    # ── POST /api/crew (unused by the SPA, but a write path all the same) ──

    def test_post_route_applies_the_same_kind_rules(self, client, fake_db, as_user_a):
        self._join(fake_db, self.PRO, "pm", {"crew_management": {"edit": True}})
        uid = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"
        assert client.post("/api/crew", json={"id": uid, "subType": "payroll_period"}).status_code == 403
        assert client.post("/api/crew", json={"id": uid, **SUB}).status_code == 200


# ── Crew follow-up (2026-11-01): merge, wages withheld, payroll survives ──────
# crew_merge.py holds the rules (unit-tested in test_crew_merge.py); these prove
# they are wired into every route that writes or reads crew data.

def _hrs(date, hours, mt=None, week="2026-W44", job="J1"):
    e = {"weekOf": week, "date": date, "jobId": job, "hours": hours}
    if mt is not None:
        e["_mt"] = mt
    return e


class TestCrewMergeRoutes:
    PRO, MINE_PRO = TestCrewRowKinds.PRO, TestCrewRowKinds.MINE_PRO
    _join, _sync = TestCrewRowKinds._join, TestCrewRowKinds._sync

    @pytest.fixture(autouse=True)
    def _fresh(self, fake_db, limiter_off):
        fake_db.project_selects = True
        main._ROLE_CACHE.clear()
        main._PERMS_CACHE.clear()
        yield
        main._ROLE_CACHE.clear()
        main._PERMS_CACHE.clear()

    def _stored(self, fake_db, rid):
        return [r["data"] for r in fake_db.upserts.get("crew", []) if r["id"] == rid][-1]

    # ── writes: merged, not replaced ──

    def test_two_managers_logging_hours_for_one_worker_both_survive(self, client, fake_db, as_user_a):
        """Audit G4: B's Tuesday was saved first; A's copy never saw it."""
        _use_org(self.MINE_PRO)
        fake_db.rows["crew"] = [_crw("CRW-1", hourlyRate=30, hoursLog=[_hrs("2026-10-27", 6, 200)])]
        self._sync(client, {"id": "CRW-1", "name": "Ana", "hourlyRate": 30, "hoursLog": [_hrs("2026-10-26", 8, 210)]})
        assert sorted((e["date"], e["hours"]) for e in self._stored(fake_db, "CRW-1")["hoursLog"]) == [
            ("2026-10-26", 8), ("2026-10-27", 6)]

    @pytest.mark.parametrize("status, kept", [("approved", 8), ("reopened", 12)])
    def test_approved_week_cannot_be_rewritten_by_a_stale_tab(self, client, fake_db, as_user_a, status, kept):
        _use_org(self.MINE_PRO)
        fake_db.rows["crew"] = [_crw("CRW-1", hoursLog=[_hrs("2026-10-26", 8)]),
                                _crw(PAY_ID, subType="payroll_period", status=status)]
        self._sync(client, {"id": "CRW-1", "hoursLog": [_hrs("2026-10-26", 12)]})
        assert [e["hours"] for e in self._stored(fake_db, "CRW-1")["hoursLog"]] == [kept]

    def test_a_pm_save_keeps_the_stored_pay(self, client, fake_db, as_user_a):
        self._join(fake_db, self.PRO, "pm", {"crew_management": {"view": True, "edit": True}})
        fake_db.rows["crew"] = [_crw("CRW-1", owner=USER_B, hourlyRate=30,
                                     payAdjustments=[{"id": "ADJ-1", "weekOf": "2026-W44"}])]
        body = self._sync(client, {"id": "CRW-1", "name": "Ana B.", "hourlyRate": 99, "payAdjustments": [],
                                   "_wagesHidden": True})
        assert body["rejected"] == []
        d = self._stored(fake_db, "CRW-1")
        assert (d["name"], d["hourlyRate"], [a["id"] for a in d["payAdjustments"]]) == ("Ana B.", 30, ["ADJ-1"])
        assert "_wagesHidden" not in d

    def test_approved_week_saved_back_from_a_redacted_copy_keeps_its_frozen_pay(self, client, fake_db, as_user_a):
        _use_org(self.MINE_PRO)
        frozen = {"CRW-1": {"totalPay": 240}}
        fake_db.rows["crew"] = [_crw(PAY_ID, subType="payroll_period", status="approved", members=frozen)]
        self._sync(client, {"id": PAY_ID, "subType": "payroll_period", "status": "approved", "_wagesHidden": True})
        assert self._stored(fake_db, PAY_ID)["members"] == frozen

    # ── reads: wages withheld from roles that may not see them ──

    @pytest.mark.parametrize("role, sees", [("pm", False), ("super", False), ("ops", True)])
    def test_get_withholds_wages_from_everyone_but_owner_and_ops(self, client, fake_db, as_user_a, role, sees):
        self._join(fake_db, self.PRO, role, {"crew_management": {"view": True}})
        fake_db.rows["crew"] = [_crw("CRW-T", owner=USER_B, hourlyRate=30, externalEmployeeId={"gusto": "9"}),
                                _crw(PAY_ID, owner=USER_B, subType="payroll_period", status="approved",
                                     members={"CRW-T": {"totalPay": 240}})]
        by = {d["id"]: d for d in client.get("/api/crew?include=payroll").json()}
        assert ("hourlyRate" in by["CRW-T"], "externalEmployeeId" in by["CRW-T"], "members" in by[PAY_ID]) == (sees,) * 3
        assert bool(by["CRW-T"].get("_wagesHidden")) is (not sees)

    def test_broadcasts_never_carry_wages_but_the_store_keeps_them(self, client, fake_db, as_user_a, monkeypatch):
        sent = []
        monkeypatch.setattr(main, "_broadcast_org_changes", lambda org_id, changes, by: sent.extend(changes))
        _use_org(self.MINE_PRO)
        self._sync(client, {"id": "CRW-1", "hourlyRate": 30, "hoursLog": []},
                   {"id": PAY_ID, "subType": "payroll_period", "status": "approved", "members": {"CRW-1": {"totalPay": 1}}})
        out = {r["id"]: r for _e, _op, recs in sent for r in recs}
        assert "hourlyRate" not in out["CRW-1"] and out["CRW-1"]["_wagesHidden"] is True
        assert "members" not in out[PAY_ID]
        assert self._stored(fake_db, "CRW-1")["hourlyRate"] == 30

    def test_post_route_merges_and_answers_a_pm_without_wages(self, client, fake_db, as_user_a):
        self._join(fake_db, self.PRO, "pm", {"crew_management": {"view": True, "edit": True}})
        uid = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"
        fake_db.rows["crew"] = [_crw(uid, owner=USER_B, hourlyRate=30)]
        r = client.post("/api/crew", json={"id": uid, "name": "Ana", "hourlyRate": 99})
        assert r.status_code == 200, r.text
        assert "hourlyRate" not in r.json()
        assert self._stored(fake_db, uid)["hourlyRate"] == 30

    def test_export_withholds_wages_from_a_pm(self, client, fake_db, as_user_a):
        self._join(fake_db, self.PRO, "pm", {"crew_management": {"view": True}})
        main.app.dependency_overrides[main.get_caller_role] = lambda: "pm"
        fake_db.rows["crew"] = [_crw("CRW-T", owner=USER_B, hourlyRate=30)]
        r = client.get("/api/export")
        assert r.status_code == 200, r.text
        crew = r.json()["data"]["crew"]
        assert [d["id"] for d in crew] == ["CRW-T"] and "hourlyRate" not in crew[0]

    def test_export_follows_the_crew_screens_rule_for_each_row(self, client, fake_db, as_user_a):
        self._join(fake_db, self.PRO, "pm", {"crew_management": {"view": True}, "subcontractors": {"view": False}})
        main.app.dependency_overrides[main.get_caller_role] = lambda: "pm"
        fake_db.rows["crew"] = [_crw("CRW-T", owner=USER_B, hourlyRate=30),
                                _crw("SUB-T", owner=USER_B, subType="subcontractor", company="Acme Electric")]
        crew = client.get("/api/export").json()["data"]["crew"]
        assert [d["id"] for d in crew] == ["CRW-T"] and "hourlyRate" not in crew[0]

    def test_export_shows_no_teammate_crew_without_the_crew_view(self, client, fake_db, as_user_a):
        self._join(fake_db, self.PRO, "coord", {})
        main.app.dependency_overrides[main.get_caller_role] = lambda: "coord"
        fake_db.rows["crew"] = [_crw("CRW-T", owner=USER_B, hourlyRate=30),
                                _crw(PAY_ID, owner=USER_B, subType="payroll_period", status="approved", members={"CRW-T": {"totalPay": 240}})]
        assert client.get("/api/export").json()["data"]["crew"] == []

    @pytest.mark.parametrize("plan, status", [("starter", "active"), ("pro", "canceled"), ("free", "inactive")])
    def test_an_owner_on_a_lapsed_or_lower_plan_still_exports_their_crew(self, client, fake_db, as_user_a, plan, status):
        """
        roster and payroll out of the export they take with them."""
        _use_org(dict(self.MINE_PRO, plan=plan, stripe_subscription_status=status))
        fake_db.rows["crew"] = [_crw("CRW-1", hourlyRate=30), _crw("SUB-1", subType="subcontractor"),
                                _crw(PAY_ID, subType="payroll_period", status="approved", members={"CRW-1": {"totalPay": 240}})]
        by = {d["id"]: d for d in client.get("/api/export").json()["data"]["crew"]}
        assert set(by) == {"CRW-1", "SUB-1", PAY_ID} and by["CRW-1"]["hourlyRate"] == 30

    def test_export_gives_the_owner_everything(self, client, fake_db, as_user_a):
        _use_org(self.MINE_PRO)
        fake_db.rows["crew"] = [_crw("CRW-1", hourlyRate=30),
                                _crw(PAY_ID, subType="payroll_period", status="approved", members={"CRW-1": {"totalPay": 240}})]
        by = {d["id"]: d for d in client.get("/api/export").json()["data"]["crew"]}
        assert by["CRW-1"]["hourlyRate"] == 30 and by[PAY_ID]["members"] == {"CRW-1": {"totalPay": 240}}

    # ── account deletion: the company's payroll survives the manager ──

    @pytest.fixture()
    def no_network(self, monkeypatch):
        import httpx
        def _refuse(*a, **k):
            raise RuntimeError("no network in tests")
        monkeypatch.setattr(httpx, "Client", _refuse)

    def _member_of(self, fake_db, owner):
        fake_db.rows["org_members"] = [{"org_id": ORG_ID, "user_id": USER_A, "invite_status": "accepted", "role": "ops"}]
        fake_db.rows["organizations"] = [{"id": ORG_ID, "owner_user_id": owner}]

    def test_a_departing_member_leaves_every_company_record_with_the_owner(self, client, fake_db, as_user_a, no_network):
        """
        member created belong to the company. Each org table is re-owned to the
        org owner BEFORE the delete sweep; personal tables are still erased."""
        self._member_of(fake_db, USER_B)
        assert client.delete("/api/account").status_code == 200
        reowned = {t for t, ups in fake_db.updates.items()
                   for f, p in ups if f == {"user_id": USER_A, "org_id": ORG_ID} and p == {"user_id": USER_B}}
        assert reowned == set(main._ORG_DATA_TABLES)
        assert {"user_id": USER_A} in fake_db.deletes.get("user_settings", [])

    def test_owner_deleting_their_own_account_reowns_nothing(self, client, fake_db, as_user_a, no_network):
        self._member_of(fake_db, USER_A)
        assert client.delete("/api/account").status_code == 200
        assert not any(t in fake_db.updates for t in main._ORG_DATA_TABLES)

    def test_a_failed_handover_deletes_nothing(self, client, fake_db, as_user_a, no_network, monkeypatch):
        self._member_of(fake_db, USER_B)
        real_table = fake_db.table

        def table(name):
            q = real_table(name)
            if name == "jobs":
                q.update = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db down"))
            return q
        monkeypatch.setattr(fake_db, "table", table)
        assert client.delete("/api/account").status_code == 503
        assert fake_db.deletes == {}


class TestDeleteNeedsEditSec31:
    PRO = TestCrewRowKinds.PRO
    _join = TestCrewRowKinds._join

    @pytest.fixture(autouse=True)
    def _fresh(self, fake_db, limiter_off):
        main._ROLE_CACHE.clear()
        main._PERMS_CACHE.clear()
        yield
        main._ROLE_CACHE.clear()
        main._PERMS_CACHE.clear()

    CASES = [("materials", "/api/materials/M-1", "materials", "M-1"),
             ("clients", "/api/clients/C-1", "clients", "C-1"),
             
             ]

    @pytest.mark.parametrize("table, path, domain, rid", CASES)
    @pytest.mark.parametrize("edit, status", [(False, 403), (True, 200)])
    def test_teammates_row(self, client, fake_db, as_user_a, table, path, domain, rid, edit, status):
        self._join(fake_db, self.PRO, "crew", {domain: {"view": True, "edit": edit}})
        fake_db.rows[table] = [{"id": rid, "user_id": USER_B, "org_id": ORG_ID}]
        assert client.delete(path).status_code == status
        assert (table in fake_db.deletes) is (status == 200)

    def test_own_row_is_always_deletable(self, client, fake_db, as_user_a):
        self._join(fake_db, self.PRO, "crew", {"materials": {"view": True, "edit": False}})
        fake_db.rows["materials"] = [{"id": "M-1", "user_id": USER_A, "org_id": ORG_ID}]
        assert client.delete("/api/materials/M-1").status_code == 200


# ── _simple_router rate limits: one counter per route, not one per 11 tables ──

class TestSimpleRouterRateLimits:
    def test_no_limiter_key_holds_more_than_one_limit(self):
        assert {k: len(v) for k, v in main.limiter._route_limits.items() if len(v) > 1} == {}

    def test_twenty_reads_of_one_simple_table_in_a_minute_are_allowed(self, client, fake_db, as_user_a):
        """GENERAL_LIMIT is 120/minute. With the 11 tables' limits stacked on one
        handler name, each request hit its URL's counter 11 times, so the 11th
        GET /api/crew in a minute was a 429 (~10/min per table per user)."""
        was = main.limiter.enabled
        main.limiter.enabled = True
        main.limiter.reset()
        try:
            codes = [client.get("/api/crew?include=payroll").status_code for _ in range(20)]
            assert codes == [200] * 20
        finally:
            main.limiter.reset()
            main.limiter.enabled = was


# ── Cron sweep secret handling ────────────────────────────────────────────────

class TestCronSweep:
    def test_unconfigured_secret_is_503(self, client, monkeypatch):
        monkeypatch.delenv("CRON_SECRET", raising=False)
        r = client.post("/api/cron/sweep-overdue-invoices")
        assert r.status_code == 503

    def test_wrong_secret_is_401(self, client, monkeypatch):
        monkeypatch.setenv("CRON_SECRET", "right-secret")
        r = client.post("/api/cron/sweep-overdue-invoices",
                        headers={"X-Cron-Secret": "wrong-secret"})
        assert r.status_code == 401

    def test_correct_secret_runs_sweep(self, client, monkeypatch, fake_db):
        monkeypatch.setenv("CRON_SECRET", "right-secret")
        fake_db.rows["invoices"] = []
        r = client.post("/api/cron/sweep-overdue-invoices",
                        headers={"X-Cron-Secret": "right-secret"})
        assert r.status_code == 200
        assert r.json()["updated"] == 0


REAL_INV_ID = "inv1756934102847k3f9zq"      # the shape mkInvoice() actually mints


def _checkout_event(event_id, inv_id, user_id, amount_cents=25000):
    return {
        "id": event_id,
        "type": "checkout.session.completed",
        "data": {"object": {
            "metadata": {"invoice_id": inv_id, "user_id": user_id},
            "amount_total": amount_cents,
            "payment_intent": "pi_test_123",
        }},
    }


@pytest.fixture()
def stripe_platform(monkeypatch, fake_db):
    """Signed-webhook plumbing for /api/stripe/platform-webhook.

    construct_event is patched on the REAL stripe module object because main.py
    does a function-local `import stripe as _stripe` — patching main.stripe
    would not intercept it.
    """
    import stripe as _stripe

    monkeypatch.setenv("STRIPE_PLATFORM_WEBHOOK_SECRET", "whsec_test")
    fake_db.pk["processed_webhook_events"] = "event_id"

    holder = {"event": None}
    monkeypatch.setattr(
        _stripe.Webhook, "construct_event",
        staticmethod(lambda payload, sig, secret: holder["event"]),
    )

    sent = []

    async def _fake_receipt(**kwargs):
        sent.append(kwargs)

    monkeypatch.setattr(main, "_send_receipt", _fake_receipt)
    return {"holder": holder, "receipts": sent, "db": fake_db}


def _seed_invoice(db, inv_id=REAL_INV_ID, user_id=USER_A):
    db.rows["invoices"] = [{
        "id": inv_id,
        "user_id": user_id,
        "data": {"id": inv_id, "status": "sent", "client": {"email": "c@example.com"}},
    }]


class TestStripePlatformWebhook:
    def _post(self, client, ctx, event):
        ctx["holder"]["event"] = event
        return client.post(
            "/api/stripe/platform-webhook",
            content=b"{}",
            headers={"stripe-signature": "t=1,v1=deadbeef"},
        )

    def test_real_text_invoice_id_is_reconciled(self, client, stripe_platform):
        """The regression this run exists to prevent: an 'inv...' id must reconcile."""
        _seed_invoice(stripe_platform["db"])
        r = self._post(client, stripe_platform,
                       _checkout_event("evt_1", REAL_INV_ID, USER_A))
        assert r.status_code == 200

        updates = stripe_platform["db"].updates.get("invoices", [])
        assert updates, "invoice was never updated — the UUID guard regressed"
        _filters, payload = updates[0]
        assert payload["status"] == "paid"
        assert payload["data"]["status"] == "paid"
        assert payload["data"].get("paidAt")
        assert len(stripe_platform["receipts"]) == 1
        assert stripe_platform["receipts"][0]["amount_paid"] == 250.0

    def test_uuid_invoice_id_still_accepted(self, client, stripe_platform):
        """Widening the shape must not reject ids that used to pass."""
        uuid_id = "dddddddd-dddd-dddd-dddd-dddddddddddd"
        _seed_invoice(stripe_platform["db"], inv_id=uuid_id)
        r = self._post(client, stripe_platform,
                       _checkout_event("evt_2", uuid_id, USER_A))
        assert r.status_code == 200
        assert stripe_platform["db"].updates.get("invoices")

    @pytest.mark.parametrize("bad_id", [
        "",                       # absent
        "../../etc/passwd",       # traversal
        "inv 123",                # whitespace
        "inv';DROP TABLE--",      # sql-ish
        "x" * 129,                # over the 128-char cap
    ])
    def test_malformed_invoice_id_is_rejected(self, client, stripe_platform, bad_id):
        _seed_invoice(stripe_platform["db"])
        r = self._post(client, stripe_platform,
                       _checkout_event("evt_bad", bad_id, USER_A))
        assert r.status_code == 200
        assert not stripe_platform["db"].updates.get("invoices")
        assert stripe_platform["receipts"] == []

    def test_non_uuid_user_id_is_still_rejected(self, client, stripe_platform):
        """invoices.user_id IS a UUID — that half of the guard must survive."""
        _seed_invoice(stripe_platform["db"])
        r = self._post(client, stripe_platform,
                       _checkout_event("evt_3", REAL_INV_ID, "not-a-uuid"))
        assert r.status_code == 200
        assert not stripe_platform["db"].updates.get("invoices")

    def test_invoice_belonging_to_another_user_is_not_touched(self, client, stripe_platform):
        _seed_invoice(stripe_platform["db"], user_id=USER_B)
        r = self._post(client, stripe_platform,
                       _checkout_event("evt_4", REAL_INV_ID, USER_A))
        assert r.status_code == 200
        assert not stripe_platform["db"].updates.get("invoices")

    def test_replayed_event_is_deduped(self, client, stripe_platform):
        _seed_invoice(stripe_platform["db"])
        first = self._post(client, stripe_platform,
                           _checkout_event("evt_dup", REAL_INV_ID, USER_A))
        second = self._post(client, stripe_platform,
                            _checkout_event("evt_dup", REAL_INV_ID, USER_A))
        assert first.status_code == second.status_code == 200
        assert second.json().get("duplicate") is True
        assert len(stripe_platform["db"].updates.get("invoices", [])) == 1
        assert len(stripe_platform["receipts"]) == 1

    def test_unsigned_request_is_refused_when_secret_absent(self, client, monkeypatch, fake_db):
        monkeypatch.delenv("STRIPE_PLATFORM_WEBHOOK_SECRET", raising=False)
        r = client.post("/api/stripe/platform-webhook", content=b"{}")
        assert r.status_code == 503


class TestStripePerUserWebhook:
    def test_real_text_invoice_id_is_reconciled(self, client, monkeypatch, fake_db):
        import stripe as _stripe

        fake_db.pk["processed_webhook_events"] = "event_id"
        fake_db.rows["user_settings"] = [
            {"user_id": USER_A, "data": {"stripeWebhookSecret": "whsec_user"}}
        ]
        _seed_invoice(fake_db)

        event = _checkout_event("evt_u1", REAL_INV_ID, USER_A)
        monkeypatch.setattr(
            _stripe.Webhook, "construct_event",
            staticmethod(lambda payload, sig, secret: event),
        )
        sent = []

        async def _fake_receipt(**kwargs):
            sent.append(kwargs)

        monkeypatch.setattr(main, "_send_receipt", _fake_receipt)

        r = client.post(
            f"/api/stripe/webhook/{USER_A}",
            content=b"{}",
            headers={"stripe-signature": "t=1,v1=deadbeef"},
        )
        assert r.status_code == 200
        assert fake_db.updates.get("invoices"), "per-user webhook did not reconcile"
        assert len(sent) == 1

    def test_non_uuid_path_user_id_is_rejected(self, client, fake_db):
        r = client.post("/api/stripe/webhook/not-a-uuid", content=b"{}")
        assert r.status_code == 400


class TestPaymentIdValidators:
    """The Pydantic half of the same defect (backend/models.py)."""

    def test_payment_link_accepts_real_invoice_id(self):
        body = models.CreatePaymentLinkBody(invoice_id=REAL_INV_ID)
        assert body.invoice_id == REAL_INV_ID

    @pytest.mark.parametrize("bad", ["", "inv 123", "../x", "y" * 129])
    def test_payment_link_rejects_malformed_id(self, bad):
        with pytest.raises(Exception):
            models.CreatePaymentLinkBody(invoice_id=bad)

    def test_paypal_preserves_real_invoice_id(self):
        """Previously coerced to None, which stripped the id out of custom_id."""
        body = models.PayPalCreateOrderRequest(
            amount=100.0, service_label="Deck repair", invoice_id=REAL_INV_ID,
        )
        assert body.invoice_id == REAL_INV_ID

    def test_paypal_still_drops_garbage_without_blocking_payment(self):
        body = models.PayPalCreateOrderRequest(
            amount=100.0, service_label="Deck repair", invoice_id="bad id!",
        )
        assert body.invoice_id is None

    def test_require_safe_id_accepts_every_minted_prefix(self):
        for entity_id in ("inv1756934102847k3f9zq", "g1748373823456",
                          "tvnd-abc_123", "tk1748373823456"):
            assert models._require_safe_id(entity_id) == entity_id


class TestRequestFileKindAndMime:
    """
    POST /api/requests/files/upload-url — the `kind` path segment and the
    kind-conditional MIME allowlist added when note attachments moved to
    Supabase Storage (2026-09-20).

    Three layers must agree or a user gets a signed URL and then fails at the
    PUT, which is worse than a clean rejection:
      1. _REQ_NOTE_MIME_OK           dashboard.html   (specific message)
      2. RequestFileUploadUrlRequest backend/models.py (these tests)
      3. storage.buckets.allowed_mime_types            (applied by hand)
    """

    @pytest.fixture
    def fake_storage(self, monkeypatch, fake_db):
        # slowapi's limiter is in-memory and shared across the whole file. This
        # class fires 27+ POSTs at a 120/minute route and runs last, so without
        # a reset a later test 429s and the failure reads as a routing bug.
        # Same reason and same shape as the four peer classes above.
        try: main.limiter.reset()
        except Exception: pass

        class _Bucket:
            def create_signed_upload_url(self, path):
                return {"signedURL": "https://storage.example/upload?p=" + path}

        class _Storage:
            def from_(self, _bucket):
                return _Bucket()

        fake_db.storage = _Storage()
        monkeypatch.setattr(main, "_normalize_storage_url", lambda u: u)

    def _post(self, client, **over):
        body = {"request_id": "r1", "file_id": "nf1",
                "file_name": "Site Notes.PDF", "mime_type": "application/pdf"}
        body.update(over)
        return client.post("/api/requests/files/upload-url", json=body)

    # -- kind drives the storage sub-path ------------------------------------

    def test_default_kind_keeps_the_historical_images_path(
        self, client, fake_db, fake_storage, as_user_a
    ):
        """Every pre-existing caller omits `kind` and must be byte-identical."""
        r = self._post(client, mime_type="image/jpeg", file_name="roof.JPG")
        assert r.status_code == 200
        path = r.json()["storage_path"]
        assert path == "user-" + USER_A + "/request-files/r1/images/nf1/roof.jpg"

    def test_notes_kind_lands_in_its_own_sub_path(
        self, client, fake_db, fake_storage, as_user_a
    ):
        r = self._post(client, kind="notes")
        assert r.status_code == 200
        path = r.json()["storage_path"]
        assert path == "user-" + USER_A + "/request-files/r1/notes/nf1/site_notes.pdf"
        assert USER_B not in path

    def test_kind_cannot_inject_a_path_segment(self, client, fake_db, fake_storage, as_user_a):
        """kind is interpolated into storage_path — it must be allowlisted, not sanitised."""
        for bad in ("../../etc", "images/../../x", "notes/..", "bogus", ""):
            r = self._post(client, kind=bad, mime_type="image/jpeg")
            assert r.status_code == 422, f"kind={bad!r} should be rejected"

    # -- the MIME allowlist is conditional on kind ---------------------------

    def test_images_kind_still_refuses_document_types(
        self, client, fake_db, fake_storage, as_user_a
    ):
        """The photo picker must not silently accept a spreadsheet."""
        for mime in ("application/msword",
                     "application/vnd.ms-excel",
                     "text/csv"):
            r = self._post(client, kind="images", mime_type=mime)
            assert r.status_code == 422, f"images should reject {mime}"

    def test_notes_kind_accepts_the_widened_set(
        self, client, fake_db, fake_storage, as_user_a
    ):
        for mime in ("image/jpeg", "image/png", "image/webp", "application/pdf",
                     "application/msword",
                     "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                     "application/vnd.ms-excel",
                     "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                     "text/plain", "text/csv"):
            r = self._post(client, kind="notes", mime_type=mime)
            assert r.status_code == 200, f"notes should accept {mime}"

    def test_heic_is_refused_for_both_kinds(self, client, fake_db, fake_storage, as_user_a):
        """
        The bucket admits HEIC, the app deliberately does not: this repo has a
        documented HEIC decode-hang class and an uploaded HEIC is undisplayable
        in most browsers. The frontend gives it a convert-to-JPG message.
        """
        for kind in ("images", "notes"):
            for mime in ("image/heic", "image/heif"):
                r = self._post(client, kind=kind, mime_type=mime)
                assert r.status_code == 422, f"{kind} should reject {mime}"

    def test_an_arbitrary_type_is_refused(self, client, fake_db, fake_storage, as_user_a):
        r = self._post(client, kind="notes", mime_type="application/x-msdownload")
        assert r.status_code == 422

    # -- auth is unchanged ---------------------------------------------------

    def test_omitting_mime_type_is_now_rejected(self, client, fake_db, fake_storage, as_user_a):
        """
        The one intentional behaviour change. Pydantic v2 does not validate
        field DEFAULTS, so under the old @field_validator("mime_type") a body
        that omitted mime_type kept "application/octet-stream" and skipped the
        allowlist entirely. The @model_validator runs unconditionally, so it is
        now a 422.

        Unreachable from the SPA — _uploadRequestFileToStorage always sends
        mime_type, and its own fallback is "application/octet-stream", which the
        OLD code already rejected when sent explicitly. Pinned so the tightening
        is deliberate rather than an accident nothing asserts.
        """
        r = client.post("/api/requests/files/upload-url",
                        json={"request_id": "r1", "file_id": "nf1", "file_name": "x"})
        assert r.status_code == 422

    def test_route_still_requires_a_jwt(self, client, fake_db, fake_storage):
        """
        No Authorization header at all is a 422, not a 401: get_current_user_id
        declares `authorization: str = Header(...)`, so FastAPI rejects the
        missing header as a validation error before the dependency body runs.
        Same allowance as TestAuth.test_missing_authorization_header_is_rejected.
        """
        r = client.post("/api/requests/files/upload-url",
                        json={"request_id": "r1", "file_id": "nf1",
                              "mime_type": "image/jpeg", "kind": "notes"})
        assert r.status_code in (401, 403, 422)

    def test_route_rejects_a_garbage_bearer_token(self, client, fake_db, fake_storage):
        """The stronger half: a PRESENT but invalid header must be a real 401."""
        r = client.post("/api/requests/files/upload-url",
                        headers={"Authorization": "Bearer not-a-jwt"},
                        json={"request_id": "r1", "file_id": "nf1",
                              "mime_type": "image/jpeg", "kind": "notes"})
        assert r.status_code == 401


# ─────────────────────────────────────────────────────────────────────────────
# Rate-limit keying (2026-09-22)
# ─────────────────────────────────────────────────────────────────────────────

import base64 as _b64
import json as _json
import security as _sec
from starlette.requests import Request as _StarletteRequest


def _mkreq(headers=None, client_host="203.0.113.7"):
    """Minimal ASGI scope — slowapi's get_remote_address reads request.client.host."""
    raw = [(k.lower().encode(), str(v).encode()) for k, v in (headers or {}).items()]
    return _StarletteRequest({
        "type": "http", "method": "POST", "path": "/api/sync",
        "headers": raw, "client": (client_host, 54321),
    })


def _mkjwt(claims):
    """An unsigned token shaped like a JWT — the key func must not verify it."""
    def seg(d):
        return _b64.urlsafe_b64encode(_json.dumps(d).encode()).rstrip(b"=").decode()
    return seg({"alg": "HS256", "typ": "JWT"}) + "." + seg(claims) + ".sig"


class TestRateLimitKeying:
    """
    security._user_or_ip_key — the limiter key.

    Per-IP keying puts everyone behind one NAT gateway in a single bucket: a
    crew sharing one office or job-site connection splits SYNC_LIMIT (30/min)
    between them. Authed traffic is keyed by JWT `sub` instead; anonymous
    traffic (webhooks, public token pages, /health) keeps the IP key.

    The key func runs before any auth dependency, so it must NEVER raise —
    an exception here is a 500 on every request that reaches it.
    """

    def test_authed_request_keys_by_jwt_subject(self):
        req = _mkreq({"authorization": "Bearer " + _mkjwt({"sub": "user-abc-123"})})
        assert _sec._user_or_ip_key(req) == "u:user-abc-123"

    def test_two_users_on_one_ip_get_separate_buckets(self):
        """The whole point: one office, one public IP, six people."""
        a = _mkreq({"authorization": "Bearer " + _mkjwt({"sub": "crew-a"})}, client_host="198.51.100.9")
        b = _mkreq({"authorization": "Bearer " + _mkjwt({"sub": "crew-b"})}, client_host="198.51.100.9")
        assert _sec._user_or_ip_key(a) != _sec._user_or_ip_key(b)

    def test_same_user_on_two_devices_shares_one_bucket(self):
        """The limit follows the person, not the phone."""
        a = _mkreq({"authorization": "Bearer " + _mkjwt({"sub": "same"})}, client_host="198.51.100.9")
        b = _mkreq({"authorization": "Bearer " + _mkjwt({"sub": "same"})}, client_host="203.0.113.4")
        assert _sec._user_or_ip_key(a) == _sec._user_or_ip_key(b)

    @pytest.mark.parametrize("sub", ["a", "ab", "abc", "abcd", "abcde", "x" * 36])
    def test_base64_padding_is_restored_for_every_length(self, sub):
        """A stripped-padding payload must decode at all four residues."""
        req = _mkreq({"authorization": "Bearer " + _mkjwt({"sub": sub})})
        assert _sec._user_or_ip_key(req) == "u:" + sub

    def test_user_key_cannot_collide_with_an_ip(self):
        """A sub that looks like an IP must still be distinguishable."""
        req = _mkreq({"authorization": "Bearer " + _mkjwt({"sub": "203.0.113.7"})},
                     client_host="203.0.113.7")
        assert _sec._user_or_ip_key(req) == "u:203.0.113.7"
        assert _sec._user_or_ip_key(req) != _sec._user_or_ip_key(_mkreq())

    def test_anonymous_request_falls_back_to_ip(self):
        assert _sec._user_or_ip_key(_mkreq()) == "203.0.113.7"

    @pytest.mark.parametrize("header", [
        "Bearer not-a-jwt",
        "Bearer a.b",
        "Bearer a.b.c.d",
        "Bearer " + "!!!not-base64!!!" + ".x.y",
        "Bearer .....",
        "Basic dXNlcjpwYXNz",
        "bearer",
        "",
        "Bearer " + "e30",
    ])
    def test_malformed_authorization_falls_back_to_ip_without_raising(self, header):
        assert _sec._user_or_ip_key(_mkreq({"authorization": header})) == "203.0.113.7"

    @pytest.mark.parametrize("claims", [
        {},
        {"sub": ""},
        {"sub": "   "},
        {"sub": None},
        {"sub": 12345},
        {"sub": ["a"]},
        {"sub": {"nested": 1}},
    ])
    def test_missing_or_non_string_sub_falls_back_to_ip(self, claims):
        req = _mkreq({"authorization": "Bearer " + _mkjwt(claims)})
        assert _sec._user_or_ip_key(req) == "203.0.113.7"

    def test_signature_is_not_verified_by_design(self):
        """
        Keying deliberately trusts the unverified `sub`: real verification runs
        immediately afterwards in get_current_user_id. A forged sub only picks
        the forger's own bucket — no worse than the spoofable IP it replaces.
        """
        req = _mkreq({"authorization": "Bearer " + _mkjwt({"sub": "forged"}) + "GARBAGE"})
        assert _sec._user_or_ip_key(req) == "u:forged"

    def test_cloudflare_header_still_used_for_anonymous_callers(self, monkeypatch):
        monkeypatch.setenv("CLOUDFLARE_PROXIED", "true")
        req = _mkreq({"cf-connecting-ip": "192.0.2.55"}, client_host="203.0.113.7")
        assert _sec._user_or_ip_key(req) == "192.0.2.55"

    def test_cloudflare_header_ignored_when_not_proxied(self, monkeypatch):
        monkeypatch.setenv("CLOUDFLARE_PROXIED", "false")
        req = _mkreq({"cf-connecting-ip": "192.0.2.55"}, client_host="203.0.113.7")
        assert _sec._user_or_ip_key(req) == "203.0.113.7"

    def test_limiter_is_wired_to_this_key_func(self):
        """Guard: the fix is inert unless the Limiter actually uses it."""
        assert _sec.limiter._key_func is _sec._user_or_ip_key


def _grp(gid, tasks, **extra):
    d = {"id": gid, "name": "Maple", "tasks": tasks}
    d.update(extra)
    return d


class TestProjectBoardTeamRules:
    TEAM = {"id": ORG_ID, "owner_user_id": USER_B, "plan": "pro", "stripe_subscription_status": "active"}

    @pytest.fixture()
    def member(self, monkeypatch, as_user_a):
        """USER_A is a non-owner org member; lead-ness is controlled per test."""
        _use_org(self.TEAM)
        state = {"lead": False}
        monkeypatch.setattr(main, "_can_access", lambda u, o, d, a: state["lead"] if (d, a) == ("jobs", "delete") else True)
        return state

    def _stored(self, fake_db, tasks, owner=USER_B, **extra):
        fake_db.rows["project_groups"] = [{"id": "g1", "user_id": owner, "org_id": ORG_ID,
                                           "data": _grp("g1", tasks, **extra)}]

    def _written(self, fake_db):
        return fake_db.upserts["project_groups"][0]["data"]

    def test_rejection_is_labelled_with_the_body_key(self, client, fake_db, as_user_a):
        fake_db.rows["project_groups"] = [{"id": "g1", "user_id": USER_B, "org_id": None, "data": _grp("g1", [])}]
        r = client.post("/api/sync", json={"groups": [_grp("g1", [], _del=[])]})
        assert any(x["entity"] == "groups" for x in r.json()["rejected"])
        assert not any(x["entity"] == "project_groups" for x in r.json()["rejected"])

    def test_teammates_editing_different_tasks_both_survive(self, client, fake_db, member):
        # stored: teammate already changed t2 (at 150); I edit t1 (at 200) holding a stale t2 (100)
        self._stored(fake_db, [{"id": "t1", "name": "A", "_mt": 100}, {"id": "t2", "name": "B2", "_mt": 150}])
        client.post("/api/sync", json={"groups": [_grp("g1", [{"id": "t1", "name": "A2", "_mt": 200},
                                                              {"id": "t2", "name": "B", "_mt": 100}], _del=[])]})
        by = {t["id"]: t["name"] for t in self._written(fake_db)["tasks"]}
        assert by == {"t1": "A2", "t2": "B2"}

    def test_task_i_never_saw_is_kept(self, client, fake_db, member):
        self._stored(fake_db, [{"id": "t1", "_mt": 1}, {"id": "tNew", "_mt": 2, "createdBy": USER_B}])
        client.post("/api/sync", json={"groups": [_grp("g1", [{"id": "t1", "_mt": 3}], _del=[])]})
        assert {t["id"] for t in self._written(fake_db)["tasks"]} == {"t1", "tNew"}

    def test_non_lead_cannot_delete_a_teammates_task(self, client, fake_db, member):
        self._stored(fake_db, [{"id": "t1", "createdBy": USER_B, "_mt": 1}])
        r = client.post("/api/sync", json={"groups": [_grp("g1", [], _del=["t1"])]})
        assert [t["id"] for t in self._written(fake_db)["tasks"]] == ["t1"]
        assert r.json()["denied_task_deletes"] == [{"group": "g1", "task": "t1"}]

    def test_task_with_no_recorded_creator_is_lead_only(self, client, fake_db, member):
        self._stored(fake_db, [{"id": "t1", "_mt": 1}])
        client.post("/api/sync", json={"groups": [_grp("g1", [], _del=["t1"])]})
        assert [t["id"] for t in self._written(fake_db)["tasks"]] == ["t1"]

    def test_non_lead_can_delete_their_own_task(self, client, fake_db, member):
        self._stored(fake_db, [{"id": "t1", "createdBy": USER_A, "_mt": 1}])
        r = client.post("/api/sync", json={"groups": [_grp("g1", [], _del=["t1"])]})
        w = self._written(fake_db)
        assert w["tasks"] == [] and "t1" in w["_gone"] and r.json()["denied_task_deletes"] == []

    def test_lead_can_delete_anyones_task(self, client, fake_db, member):
        member["lead"] = True
        self._stored(fake_db, [{"id": "t1", "createdBy": USER_B, "_mt": 1}])
        client.post("/api/sync", json={"groups": [_grp("g1", [], _del=["t1"])]})
        assert self._written(fake_db)["tasks"] == []

    def test_creator_is_stamped_by_the_server_and_cannot_be_forged(self, client, fake_db, member):
        self._stored(fake_db, [{"id": "t1", "createdBy": USER_B, "_mt": 1}])
        client.post("/api/sync", json={"groups": [_grp("g1", [{"id": "t1", "createdBy": USER_A, "_mt": 2},
                                                              {"id": "t9", "createdBy": USER_B, "_mt": 2}], _del=[])]})
        by = {t["id"]: t.get("createdBy") for t in self._written(fake_db)["tasks"]}
        assert by == {"t1": USER_B, "t9": USER_A}

    def test_stale_copy_does_not_resurrect_but_undo_does(self, client, fake_db, member):
        self._stored(fake_db, [], _gone={"t1": 1000})
        client.post("/api/sync", json={"groups": [_grp("g1", [{"id": "t1", "_mt": 500}], _del=[])]})
        assert self._written(fake_db)["tasks"] == []
        fake_db.upserts.clear()
        client.post("/api/sync", json={"groups": [_grp("g1", [{"id": "t1", "_mt": 2000}], _del=[])]})
        assert [t["id"] for t in self._written(fake_db)["tasks"]] == ["t1"]

    def test_non_lead_may_move_a_teammates_task_to_another_list(self, client, fake_db, member):
        fake_db.rows["project_groups"] = [
            {"id": "g1", "user_id": USER_B, "org_id": ORG_ID, "data": _grp("g1", [{"id": "t1", "createdBy": USER_B, "_mt": 1}])},
            {"id": "g2", "user_id": USER_B, "org_id": ORG_ID, "data": _grp("g2", [])},
        ]
        r = client.post("/api/sync", json={"groups": [_grp("g1", [], _del=["t1"]),
                                                    _grp("g2", [{"id": "t1", "createdBy": USER_A, "_mt": 5}], _del=[])]})
        w = {x["id"]: x["data"] for x in fake_db.upserts["project_groups"]}
        assert w["g1"]["tasks"] == [] and w["g2"]["tasks"][0]["createdBy"] == USER_B
        assert r.json()["denied_task_deletes"] == []

    def test_moving_a_legacy_task_does_not_make_the_mover_its_creator(self, client, fake_db, member):
        fake_db.rows["project_groups"] = [
            {"id": "g1", "user_id": USER_B, "org_id": ORG_ID, "data": _grp("g1", [{"id": "t1", "_mt": 1}])},
            {"id": "g2", "user_id": USER_B, "org_id": ORG_ID, "data": _grp("g2", [])},
        ]
        client.post("/api/sync", json={"groups": [_grp("g1", [], _del=["t1"]), _grp("g2", [{"id": "t1", "_mt": 5}], _del=[])]})
        w = {x["id"]: x["data"] for x in fake_db.upserts["project_groups"]}
        assert "createdBy" not in w["g2"]["tasks"][0]

    def test_leaving_out_del_cannot_bypass_the_delete_rule(self, client, fake_db, member):
        # A request with no _del (older client, or a hand-made request) treats every
        # omission as a deletion — but still under the same rule: a non-lead can't
        # remove a teammate's task, only their own.
        self._stored(fake_db, [{"id": "t1", "createdBy": USER_B}, {"id": "t2"}, {"id": "t3", "createdBy": USER_A}])
        r = client.post("/api/sync", json={"groups": [_grp("g1", [])]})   # no _del key
        assert sorted(t["id"] for t in self._written(fake_db)["tasks"]) == ["t1", "t2"]
        assert {d["task"] for d in r.json()["denied_task_deletes"]} == {"t1", "t2"}

    def test_older_client_lead_still_deletes_by_omission(self, client, fake_db, member):
        member["lead"] = True
        self._stored(fake_db, [{"id": "t1", "createdBy": USER_B}, {"id": "t2"}])
        client.post("/api/sync", json={"groups": [_grp("g1", [{"id": "t2"}])]})
        assert [t["id"] for t in self._written(fake_db)["tasks"]] == ["t2"]

    def test_deleting_a_job_in_an_org_deletes_only_that_orgs_lists(self, client, fake_db, member):
        member["lead"] = True
        fake_db.rows["jobs"] = [{"id": "job1", "user_id": USER_B, "org_id": ORG_ID, "data": {}}]
        fake_db.rows["project_groups"] = [
            {"id": "g1", "user_id": USER_B, "org_id": ORG_ID, "data": {"linkedJobId": "job1"}},
            {"id": "gX", "user_id": "zzzzzzzz-zzzz-zzzz-zzzz-zzzzzzzzzzzz", "org_id": "other-org", "data": {"linkedJobId": "job1"}},
        ]
        monkeypatch_perm = main._resolve_permissions_for_org_id
        main._resolve_permissions_for_org_id = lambda u, o: main._all_true_permissions()
        try:
            assert client.delete("/api/jobs/job1").status_code == 200
        finally:
            main._resolve_permissions_for_org_id = monkeypatch_perm
        assert [d["id"] for d in fake_db.deletes["project_groups"]] == ["g1"]

    def test_broadcast_carries_the_merged_list(self, client, fake_db, member, monkeypatch):
        sent = []
        monkeypatch.setattr(main, "_broadcast_org_changes", lambda org_id, changes, by: sent.extend(changes))
        self._stored(fake_db, [{"id": "t1", "createdBy": USER_B, "_mt": 1}])
        client.post("/api/sync", json={"groups": [_grp("g1", [], _del=["t1"])]})
        grp = [c for c in sent if c[0] == "groups"][0][2][0]
        assert [t["id"] for t in grp["tasks"]] == ["t1"] and "_del" not in grp

    def test_list_delete_non_lead_non_creator_is_403(self, client, fake_db, member):
        self._stored(fake_db, [], owner=USER_B)
        assert client.delete("/api/groups/g1").status_code == 403
        assert not fake_db.deletes.get("project_groups")

    def test_list_delete_by_its_creator_is_allowed(self, client, fake_db, member):
        self._stored(fake_db, [], owner=USER_A)
        assert client.delete("/api/groups/g1").status_code == 200
        assert fake_db.deletes["project_groups"] == [{"id": "g1"}]

    def test_list_delete_by_a_lead_is_allowed(self, client, fake_db, member):
        member["lead"] = True
        self._stored(fake_db, [], owner=USER_B)
        assert client.delete("/api/groups/g1").status_code == 200

    def test_deleting_a_job_deletes_its_task_lists(self, client, fake_db, as_user_a):
        fake_db.rows["jobs"] = [{"id": "job1", "user_id": USER_A, "org_id": None, "data": {"linkedGroupId": "g2"}}]
        fake_db.rows["project_groups"] = [
            {"id": "g1", "user_id": USER_A, "org_id": None, "data": {"linkedJobId": "job1"}},
            {"id": "g2", "user_id": USER_A, "org_id": None, "data": {}},
            {"id": "g3", "user_id": USER_A, "org_id": None, "data": {"linkedJobId": "other"}},
        ]
        assert client.delete("/api/jobs/job1").status_code == 200
        gone = sorted(d["id"] for d in fake_db.deletes["project_groups"])
        assert gone == ["g1", "g2"]

    def test_unused_task_delete_route_is_lead_only(self, client, fake_db, member):
        fake_db.rows["tasks"] = [{"id": "t1", "user_id": USER_B, "org_id": ORG_ID}]
        assert client.delete("/api/tasks/t1").status_code == 403


class TestUploadRetryAfterTheFileAlreadyLanded:
    """
    Job photos, project documents and punch files build the storage path from a
    per-pick id. When an upload lands but the phone never hears back, the retry
    asks for a second signed URL and Storage refuses with "Duplicate". That used
    to be a 500, so the retry failed forever. It now answers `exists: true`.
    A real storage failure must still be a 500.
    """

    ROUTES = [
        ("/api/jobs/photos/upload-url",
         {"photo_id": "ph1", "job_id": "job1", "file_name": "a.jpg", "mime_type": "image/jpeg"},
         "/job-photos/job1/ph1/a.jpg"),
        ("/api/projectdocs/files/upload-url",
         {"job_id": "job1", "doc_id": "d1", "file_id": "f1", "file_name": "plan.pdf", "mime_type": "application/pdf"},
         "/project-doc-files/job1/d1/f1/plan.pdf"),
        ("/api/punch/files/upload-url",
         {"job_id": "job1", "item_id": "p1", "file_id": "f1", "file_name": "crack.jpg", "mime_type": "image/jpeg"},
         "/punch-files/job1/p1/f1/crack.jpg"),
    ]

    @pytest.fixture
    def storage(self, monkeypatch, fake_db):
        try: main.limiter.reset()
        except Exception: pass
        state = {"error": None, "asked": []}

        class _Bucket:
            def create_signed_upload_url(self, path):
                state["asked"].append(path)
                if state["error"]:
                    raise Exception(state["error"])
                return {"signedURL": "https://storage.example/upload?p=" + path}

        class _Storage:
            def from_(self, _bucket):
                return _Bucket()

        fake_db.storage = _Storage()
        monkeypatch.setattr(main, "_normalize_storage_url", lambda u: u)
        return state

    @pytest.mark.parametrize("route,body,tail", ROUTES)
    def test_first_upload_gets_a_signed_url(self, client, fake_db, as_user_a, storage, route, body, tail):
        r = client.post(route, json=body)
        assert r.status_code == 200
        assert r.json()["upload_url"].startswith("https://storage.example/upload")
        assert r.json()["storage_path"].endswith(tail)
        assert "exists" not in r.json()

    @pytest.mark.parametrize("route,body,tail", ROUTES)
    @pytest.mark.parametrize("error", [
        "{'statusCode': 400, 'error': 'Duplicate', 'message': 'The resource already exists'}",
        "{'statusCode': 409, 'error': 'Conflict'}",
    ])
    def test_a_retry_is_told_the_file_is_already_there(self, client, fake_db, as_user_a, storage, route, body, tail, error):
        storage["error"] = error
        r = client.post(route, json=body)
        assert r.status_code == 200
        assert r.json().get("exists") is True
        assert "upload_url" not in r.json()
        path = r.json()["storage_path"]
        assert path.endswith(tail)
        # Still the caller's own prefix: "already there" never describes someone else's file.
        assert path.startswith(("user-" + USER_A, "org-"))
        assert storage["asked"] == [path]

    @pytest.mark.parametrize("route,body,tail", ROUTES)
    def test_a_real_storage_failure_is_still_an_error(self, client, fake_db, as_user_a, storage, route, body, tail):
        storage["error"] = "{'statusCode': 503, 'error': 'storage unavailable'}"
        r = client.post(route, json=body)
        assert r.status_code == 500

    @pytest.mark.parametrize("route,body,tail", ROUTES)
    def test_no_login_no_answer(self, client, fake_db, storage, route, body, tail):
        storage["error"] = "Duplicate"
        r = client.post(route, json=body)
        assert r.status_code in (401, 403, 422)
        assert "exists" not in r.text and storage["asked"] == []


class _FakeResendResponse:
    def __init__(self, ok=True):
        self.is_success = ok
        self.status_code = 200 if ok else 422
        self.text = "ok" if ok else "domain not verified"


@pytest.fixture()
def fake_resend(monkeypatch):
    """Replaces httpx.AsyncClient (which _send_receipt imports locally) and
    records every email it is asked to send."""
    import httpx
    box = {"ok": True, "sent": []}

    class _Client:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, url, headers=None, json=None, timeout=None):
            box["sent"].append({"url": url, "json": json, "headers": headers})
            return _FakeResendResponse(box["ok"])

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    monkeypatch.setenv("RESEND_API_KEY", "re_test_platform")
    return box


def _paid_invoice(owner=USER_A, org=None, **over):
    data = {"id": "inv-r1", "invoiceNum": "1042", "status": "paid",
            "paidAt": "2026-11-03T20:00:00.000Z", "amountPaid": 500,
            "payment": {"method": "check", "reference": "Check 2231"},
            "client": {"name": "Dana Roe", "email": "dana@example.com"},
            "lineItems": [{"name": "Deck repair", "qty": 1, "unitPrice": 500}]}
    data.update(over)
    return {"id": "inv-r1", "user_id": owner, "org_id": org, "status": data["status"], "data": data}


@pytest.mark.usefixtures("limiter_off")
class TestReceiptEmailRoute:
    PRO = TestCrewRowKinds.PRO
    _join = TestCrewRowKinds._join
    URL = "/api/invoices/inv-r1/receipt/email"

    @pytest.fixture(autouse=True)
    def _fresh(self, fake_db):
        main._ROLE_CACHE.clear(); main._PERMS_CACHE.clear()
        fake_db.rows["user_settings"] = [
            {"user_id": USER_A, "data": {"companyName": "A Builders", "ownerEmail": "owner-a@example.com"}},
            {"user_id": USER_B, "data": {"companyName": "B Builders", "ownerEmail": "owner-b@example.com"}},
        ]
        yield
        main._ROLE_CACHE.clear(); main._PERMS_CACHE.clear()

    def test_no_login_is_refused(self, client, fake_db, fake_resend):
        fake_db.rows["invoices"] = [_paid_invoice()]
        assert client.post(self.URL, json={}).status_code == 422     # no Authorization header at all
        assert client.post(self.URL, json={}, headers={"Authorization": "Bearer nope"}).status_code == 401
        assert fake_resend["sent"] == []

    def test_sends_the_client_copy_only_and_records_nothing(self, client, fake_db, as_user_a, fake_resend):
        fake_db.rows["invoices"] = [_paid_invoice()]
        r = client.post(self.URL, json={})
        assert r.status_code == 200 and r.json() == {"sent": True, "to": "dana@example.com"}
        assert len(fake_resend["sent"]) == 1, "the owner must not be emailed for a receipt they sent themself"
        mail = fake_resend["sent"][0]["json"]
        assert mail["to"] == ["dana@example.com"]
        assert mail["reply_to"] == "owner-a@example.com"
        assert "1042" in mail["subject"]
        assert "Check 2231" in mail["html"] and ">Check<" in mail["html"] and "$500.00" in mail["html"]
        assert "receipts" not in fake_db.upserts, "a hand-sent receipt must not enter the receipts table"
        assert "invoices" not in fake_db.updates and "invoices" not in fake_db.upserts

    def test_recipient_and_invoice_cannot_be_supplied_by_the_browser(self, client, fake_db, as_user_a, fake_resend):
        fake_db.rows["invoices"] = [_paid_invoice()]
        r = client.post(self.URL, json={"to": "attacker@example.com",
                                        "invoice": {"client": {"email": "attacker@example.com"}}})
        assert r.status_code == 200
        assert fake_resend["sent"][0]["json"]["to"] == ["dana@example.com"]

    def test_another_tenants_invoice_is_404(self, client, fake_db, as_user_a, fake_resend):
        fake_db.rows["invoices"] = [_paid_invoice(owner=USER_B)]
        assert client.post(self.URL, json={}).status_code == 404
        assert fake_resend["sent"] == []

    @pytest.mark.parametrize("edit, status", [(False, 403), (True, 200)])
    def test_a_member_needs_invoices_edit(self, client, fake_db, as_user_a, fake_resend, edit, status):
        self._join(fake_db, self.PRO, "crew", {"invoices": {"view": True, "edit": edit}})
        fake_db.rows["invoices"] = [_paid_invoice(owner=USER_B, org=ORG_ID)]
        assert client.post(self.URL, json={}).status_code == status
        assert len(fake_resend["sent"]) == (1 if status == 200 else 0)

    def test_a_teammate_sends_as_the_business_that_owns_the_invoice(self, client, fake_db, as_user_a, fake_resend):
        self._join(fake_db, self.PRO, "crew", {"invoices": {"view": True, "edit": True}})
        fake_db.rows["invoices"] = [_paid_invoice(owner=USER_B, org=ORG_ID)]
        assert client.post(self.URL, json={}).status_code == 200
        mail = fake_resend["sent"][0]["json"]
        assert mail["from"].startswith("B Builders") and mail["reply_to"] == "owner-b@example.com"

    @pytest.mark.parametrize("status", ["draft", "sent", "past-due", "cancelled"])
    def test_an_unpaid_invoice_has_no_receipt(self, client, fake_db, as_user_a, fake_resend, status):
        fake_db.rows["invoices"] = [_paid_invoice(status=status)]
        assert client.post(self.URL, json={}).status_code == 409
        assert fake_resend["sent"] == []

    def test_no_client_email_is_422(self, client, fake_db, as_user_a, fake_resend):
        fake_db.rows["invoices"] = [_paid_invoice(client={"name": "Dana Roe"})]
        assert client.post(self.URL, json={}).status_code == 422
        assert fake_resend["sent"] == []

    def test_a_failed_send_is_reported_not_swallowed(self, client, fake_db, as_user_a, fake_resend):
        fake_resend["ok"] = False
        fake_db.rows["invoices"] = [_paid_invoice()]
        r = client.post(self.URL, json={})
        assert r.status_code == 502
        assert "domain not verified" not in r.text, "the provider's raw answer is not for the browser"

    def test_no_mail_key_is_503(self, client, fake_db, as_user_a, fake_resend, monkeypatch):
        monkeypatch.delenv("RESEND_API_KEY", raising=False)
        fake_db.rows["invoices"] = [_paid_invoice()]
        assert client.post(self.URL, json={}).status_code == 503
        assert "receipts" not in fake_db.upserts

    def test_language_follows_the_hint_then_the_client(self, client, fake_db, as_user_a, fake_resend):
        fake_db.rows["invoices"] = [_paid_invoice()]
        client.post(self.URL, json={"lang": "es"})
        fake_db.rows["invoices"] = [_paid_invoice(client={"name": "Dana", "email": "d@example.com", "msgLang": "es"})]
        client.post(self.URL, json={})
        client.post(self.URL, json={"lang": "<script>"})
        subs = [m["json"]["subject"] for m in fake_resend["sent"]]
        assert subs[0].startswith("Recibo de pago") and subs[1].startswith("Recibo de pago")
        assert subs[2].startswith("Recibo de pago"), "an unknown hint falls back to the client's language"
        assert ">Cheque<" in fake_resend["sent"][0]["json"]["html"]

    def test_amount_falls_back_to_the_invoice_total(self, client, fake_db, as_user_a, fake_resend):
        inv = _paid_invoice()
        inv["data"].pop("amountPaid"); inv["data"].pop("payment")
        fake_db.rows["invoices"] = [inv]
        assert client.post(self.URL, json={}).status_code == 200
        html = fake_resend["sent"][0]["json"]["html"]
        assert "$500.00" in html and "Payment Method" not in html and "PayPal" not in html


class TestReceiptHtml:
    INV = {"invoiceNum": "77", "client": {"name": "Dana"}, "lineItems": [{"name": "Work", "qty": 2, "unitPrice": 100}]}

    def _html(self, method="cash", ref="", amount=200.0, inv=None, **kw):
        return main._build_receipt_html(inv or self.INV, method, ref, amount, "2026-11-03T20:00:00.000Z", "Co", **kw)

    @pytest.mark.parametrize("method, label", [
        ("stripe", "Card (Stripe)"), ("paypal", "PayPal"), ("cash", "Cash"), ("check", "Check"),
        ("bank", "Bank transfer"), ("zelle", "Zelle"), ("card", "Card"), ("other", "Other")])
    def test_each_method_prints_its_own_label(self, method, label):
        assert ">" + label + "<" in self._html(method)

    @pytest.mark.parametrize("method", ["", None, "venmo", "<b>"])
    def test_an_unknown_method_prints_no_method_line(self, method):
        html = self._html(method)
        assert "Payment Method" not in html and "PayPal" not in html

    def test_a_hand_recorded_payment_prints_a_date_without_a_time(self):
        assert "November 3, 2026" in self._html("cash") and "UTC" not in self._html("cash")
        assert "November 3, 2026 · 20:00 UTC" in self._html("stripe")

    def test_total_balance_and_installment(self):
        inv = dict(self.INV, installment={"index": 2, "of": 4})
        html = self._html(inv=inv)
        assert "Payment 2 of 4" in html and "Invoice Total" in html
        assert "Balance on this invoice" in html and "$0.00" in html
        assert "Payment 2 of 4" not in self._html()

    def test_every_user_value_is_escaped(self):
        x = "<script>alert(1)</script>"
        inv = {"invoiceNum": x, "client": {"name": x, "company": x}, "salesperson": x,
               "lineItems": [{"name": x, "qty": x, "unitPrice": 1}], "installment": {"index": x, "of": x}}
        for owner_copy in (False, True):
            html = main._build_receipt_html(inv, "check", x, 1.0, x, x, owner_copy=owner_copy)
            assert "<script>" not in html

    def test_spanish(self):
        html = self._html("cash", lang="es")
        assert "Pago recibido" in html and ">Efectivo<" in html and "3 de noviembre de 2026" in html
        assert "Payment Received" in self._html("cash", lang="es", owner_copy=True), "the owner copy stays English"


class TestWebhookRecordsHowItWasPaid:
    """The invoice itself must say how it was paid, or its receipt (in the app
    and on the client's link) has no method, reference or amount to show."""

    def test_stripe_platform_payment_is_stamped_on_the_invoice(self, client, stripe_platform):
        _seed_invoice(stripe_platform["db"])
        stripe_platform["holder"]["event"] = _checkout_event("evt_pay_1", REAL_INV_ID, USER_A)
        r = client.post("/api/stripe/platform-webhook", content=b"{}", headers={"stripe-signature": "t=1,v1=deadbeef"})
        assert r.status_code == 200
        data = stripe_platform["db"].updates["invoices"][0][1]["data"]
        assert data["payment"] == {"method": "stripe", "reference": "pi_test_123"}
        assert data["amountPaid"] == 250.0
        assert data["status"] == "paid" and data["paidAt"]

    def test_a_zero_or_bad_amount_leaves_amount_paid_alone(self):
        d = {"amountPaid": 40}
        main._stamp_processor_payment(d, "paypal", "TXN1", 0)
        assert d["amountPaid"] == 40 and d["payment"] == {"method": "paypal", "reference": "TXN1"}
        main._stamp_processor_payment(d, "paypal", "TXN1", "?")
        assert d["amountPaid"] == 40


class TestSendReceiptDefaultsUnchanged:
    """The webhook path keeps doing what it did: both copies, and a receipts row."""

    def test_webhook_style_call_emails_both_and_records(self, fake_db, fake_resend):
        import asyncio
        fake_db.rows["user_settings"] = [{"user_id": USER_A, "data": {"companyName": "A", "ownerEmail": "o@example.com"}}]
        out = asyncio.run(main._send_receipt(
            db=fake_db, user_id=USER_A, inv_id="inv-r1", inv_data=_paid_invoice()["data"],
            payment_method="stripe", transaction_id="pi_1", amount_paid=500.0))
        assert out == {"client_sent": True, "error": None}
        assert [m["json"]["to"] for m in fake_resend["sent"]] == [["dana@example.com"], ["o@example.com"]]
        row = fake_db.upserts["receipts"][0]
        assert row["receipt_sent"] and row["owner_notified"] and row["payment_method"] == "stripe"


# ── Files attached to records: invoice, Project Board task, job (2026-11-10) ──

class TestRecordAttachmentFiles:
    """
    Invoice attachments, board task files and job attachments used to travel
    inside the record as base64. They now go to storage through one trio. The
    path is pinned to the caller's own prefix and a /record-files/ segment, so
    it can neither sign nor remove another tenant's file or another trio's.
    """

    UP = "/api/attachments/files/upload-url"
    BODY = {"kind": "invoice", "record_id": "INV-1", "file_id": "f1",
            "file_name": "Signed Contract.PDF", "mime_type": "application/pdf"}
    ORG = {"id": "11111111-1111-1111-1111-111111111111", "plan": "pro"}

    @pytest.fixture
    def storage(self, monkeypatch, fake_db):
        try: main.limiter.reset()
        except Exception: pass
        state = {"error": None, "asked": [], "signed": [], "removed": [], "buckets": []}

        class _Bucket:
            def create_signed_upload_url(self, path):
                state["asked"].append(path)
                if state["error"]:
                    raise Exception(state["error"])
                return {"signedURL": "https://storage.example/upload?p=" + path}
            def create_signed_url(self, path, ttl):
                state["signed"].append(path)
                return {"signedURL": "https://storage.example/get?p=" + path}
            def remove(self, paths):
                state["removed"].extend(paths)

        class _Storage:
            def from_(self, bucket):
                state["buckets"].append(bucket)
                return _Bucket()

        fake_db.storage = _Storage()
        monkeypatch.setattr(main, "_normalize_storage_url", lambda u: u)
        return state

    def test_upload_url_is_built_under_the_callers_own_prefix(self, client, fake_db, as_user_a, storage):
        r = client.post(self.UP, json=self.BODY)
        assert r.status_code == 200
        assert r.json()["storage_path"] == "user-" + USER_A + "/record-files/invoice/INV-1/f1/signed_contract.pdf"
        assert r.json()["upload_url"].startswith("https://storage.example/upload")
        assert storage["buckets"] == ["project-doc-files"]

    def test_an_org_member_uploads_under_the_org_prefix(self, client, fake_db, as_user_a, storage):
        _use_org(self.ORG)
        r = client.post(self.UP, json=dict(self.BODY, kind="task", record_id="g1-t1"))
        assert r.status_code == 200
        assert r.json()["storage_path"].startswith("org-" + self.ORG["id"] + "/record-files/task/g1-t1/f1/")

    @pytest.mark.parametrize("kind", ["invoice", "task", "job"])
    def test_every_kind_is_accepted(self, client, fake_db, as_user_a, storage, kind):
        assert client.post(self.UP, json=dict(self.BODY, kind=kind)).status_code == 200

    @pytest.mark.parametrize("patch", [
        {"kind": "tax"}, {"kind": "../x"},
        {"record_id": "a/b"}, {"record_id": ".."}, {"file_id": "f 1"}, {"file_id": ""},
        {"mime_type": "text/html"}, {"mime_type": "image/svg+xml"}, {"mime_type": "application/x-msdownload"},
    ])
    def test_bad_input_is_refused_before_storage_is_asked(self, client, fake_db, as_user_a, storage, patch):
        r = client.post(self.UP, json=dict(self.BODY, **patch))
        assert r.status_code == 422
        assert storage["asked"] == []

    @pytest.mark.parametrize("mime", ["text/csv", "text/plain", "image/heic", "image/gif",
                                      "application/vnd.ms-excel", "application/msword"])
    def test_common_business_formats_are_accepted(self, client, fake_db, as_user_a, storage, mime):
        assert client.post(self.UP, json=dict(self.BODY, mime_type=mime)).status_code == 200

    def test_a_file_name_cannot_leave_its_folder(self, client, fake_db, as_user_a, storage):
        r = client.post(self.UP, json=dict(self.BODY, file_name="../../other/secret.pdf"))
        assert r.status_code == 200
        path = r.json()["storage_path"]
        assert path.startswith("user-" + USER_A + "/record-files/invoice/INV-1/f1/")
        assert ".." not in path and path.count("/") == 5

    def test_an_accented_file_name_is_stored_under_a_plain_one(self, client, fake_db, as_user_a, storage):
        r = client.post(self.UP, json=dict(self.BODY, file_name="Presupuesto baño (revisión).PDF"))
        assert r.status_code == 200
        name = r.json()["storage_path"].rsplit("/", 1)[1]
        assert name.isascii() and name.endswith(".pdf") and " " not in name

    def test_a_retry_is_told_the_file_is_already_there(self, client, fake_db, as_user_a, storage):
        storage["error"] = "{'statusCode': 400, 'error': 'Duplicate', 'message': 'The resource already exists'}"
        r = client.post(self.UP, json=self.BODY)
        assert r.status_code == 200 and r.json().get("exists") is True
        assert r.json()["storage_path"].startswith("user-" + USER_A + "/record-files/")
        assert "upload_url" not in r.json()

    def test_a_real_storage_failure_is_still_an_error(self, client, fake_db, as_user_a, storage):
        storage["error"] = "{'statusCode': 503, 'error': 'storage unavailable'}"
        assert client.post(self.UP, json=self.BODY).status_code == 500

    def test_no_login_no_answer(self, client, fake_db, storage):
        for route, body in [(self.UP, self.BODY),
                            ("/api/attachments/files/download-url", {"storage_path": "user-x/record-files/invoice/a/b/c.pdf"}),
                            ("/api/attachments/files/delete", {"storage_path": "user-x/record-files/invoice/a/b/c.pdf"})]:
            r = client.post(route, json=body)
            assert r.status_code in (401, 403, 422)
        assert storage["asked"] == [] and storage["signed"] == [] and storage["removed"] == []

    OWN = "user-" + USER_A + "/record-files/invoice/INV-1/f1/a.pdf"

    @pytest.mark.parametrize("route,key", [("/api/attachments/files/download-url", "signed"),
                                           ("/api/attachments/files/delete", "removed")])
    def test_own_file_is_signed_and_removed(self, client, fake_db, as_user_a, storage, route, key):
        r = client.post(route, json={"storage_path": self.OWN})
        assert r.status_code == 200
        assert storage[key] == [self.OWN]


    def test_a_solo_path_is_refused_once_the_caller_acts_in_an_org(self, client, fake_db, as_user_a, storage):
        _use_org(self.ORG)
        r = client.post("/api/attachments/files/delete", json={"storage_path": self.OWN})
        assert r.status_code == 403 and storage["removed"] == []

    def test_the_project_docs_trio_cannot_touch_a_record_file(self, client, fake_db, as_user_a, storage):
        for route in ("/api/projectdocs/files/download-url", "/api/projectdocs/files/delete"):
            assert client.post(route, json={"storage_path": self.OWN}).status_code == 422
        assert storage["signed"] == [] and storage["removed"] == []


class TestPublicInvoiceLeavesOutInternalFields:
    """
    """

    TOKEN = "ab" * 32

    def _seed(self, fake_db, data):
        fake_db.rows["invoices"] = [{"id": "INV-9", "user_id": USER_A, "public_token": self.TOKEN, "data": data}]


    def test_an_invoice_without_them_is_returned_whole(self, client, fake_db):
        try: main.limiter.reset()
        except Exception: pass
        data = {"id": "INV-9", "status": "sent", "total": 50}
        self._seed(fake_db, data)
        assert client.get("/api/public/invoice/" + self.TOKEN).json()["invoice"] == data


class TestTooLargeAnswerIsReadableByTheApp:
    """
    The body-size check runs outside the CORS layer. Without CORS headers on
    its 413 the browser hides the answer and the app can only see "network
    error", so a record that is too large looked exactly like being offline
    and was re-sent forever.
    """

    BIG = b'{"jobs":[{"id":"j1","pad":"' + b"x" * (600 * 1024) + b'"}]}'

    def test_413_carries_cors_headers_for_the_app_origin(self, client):
        r = client.post("/api/sync", content=self.BIG,
                        headers={"Origin": "https://app.example.com", "Content-Type": "application/json"})
        assert r.status_code == 413
        assert r.headers.get("access-control-allow-origin") == "https://app.example.com"
        assert "too large" in r.json()["detail"]

    def test_413_gives_an_unknown_origin_nothing(self, client):
        r = client.post("/api/sync", content=self.BIG,
                        headers={"Origin": "https://evil.example", "Content-Type": "application/json"})
        assert r.status_code == 413
        assert "access-control-allow-origin" not in r.headers

    def test_a_small_request_is_not_touched(self, client, fake_db):
        r = client.post("/api/sync", content=b"{}",
                        headers={"Origin": "https://app.example.com", "Content-Type": "application/json"})
        assert r.status_code != 413


# ── A stale save must never undo a payment (2026-11-15) ───────────────────────

class TestAStaleSaveNeverUndoesAPayment:
    """
    /api/sync stored whatever status the app sent. A copy of an invoice loaded
    before a payment arrived (an open form, a background tab, a second device, a
    retried save, an older backup) put it back to "sent" and dropped the paid
    date, amount and method, and a Stripe or PayPal payment could not repair
    itself because a re-delivered event is ignored. The rule is in
    invoice_guard.py (tests/test_invoice_guard.py); these tests pin where it is
    applied: both columns, the answer, the broadcast, and the update route.
    """

    PAID_AT = "2026-11-14T18:00:00.000Z"
    PAID = {"id": "inv1", "status": "paid", "invoiceNum": 1042, "total": 1200, "notes": "old",
            "paidAt": PAID_AT, "amountPaid": 1200, "payment": {"method": "stripe", "reference": "pi_1"},
            "receiptSentAt": "2026-11-14T18:00:05Z", "receiptSentVia": "email"}
    PAID_KEYS = ("paidAt", "amountPaid", "payment", "receiptSentAt", "receiptSentVia")

    @pytest.fixture
    def paid(self, fake_db):
        try: main.limiter.reset()
        except Exception: pass
        # As PostgREST answers: only the selected columns. The guard needs `data`,
        # so a select that forgets it fails here instead of passing by accident.
        fake_db.project_selects = True
        # A stored invoice always carries its number in the column too.
        fake_db.rows["invoices"] = [{"id": "inv1", "user_id": USER_A, "org_id": None, "status": "paid", "invoice_num": 1042, "data": dict(self.PAID)}]
        return fake_db

    def _stale(self, **over):
        rec = {"id": "inv1", "status": "sent", "invoiceNum": 1042, "total": 1200, "notes": "edited on the phone"}
        rec.update(over)
        return rec

    def test_a_copy_that_never_saw_the_payment_keeps_it_and_saves_the_edit(self, client, paid, as_user_a):
        r = client.post("/api/sync", json={"invoices": [self._stale()]})
        assert r.status_code == 200
        row = paid.upserts["invoices"][0]
        assert row["status"] == "paid"                              # the typed column
        assert row["data"]["status"] == "paid"                      # and the record
        for k in self.PAID_KEYS:
            assert row["data"][k] == self.PAID[k], k
        assert row["data"]["notes"] == "edited on the phone"        # the user's edit is not dropped
        body = r.json()
        assert body["rejected"] == [] and body["synced"]["invoices"] == 1
        assert body["kept_paid"] == [{"id": "inv1", "status": "paid", **{k: self.PAID[k] for k in self.PAID_KEYS}}]

    @pytest.mark.parametrize("status", ["past-due", "draft", "cancelled"])
    def test_no_other_status_undoes_it_either(self, client, paid, as_user_a, status):
        r = client.post("/api/sync", json={"invoices": [self._stale(status=status)]})
        row = paid.upserts["invoices"][0]
        assert row["status"] == "paid" and row["data"]["paidAt"] == self.PAID_AT
        assert [k["id"] for k in r.json()["kept_paid"]] == ["inv1"]

    def test_a_deliberate_unpay_by_a_copy_that_knew_goes_through(self, client, paid, as_user_a):
        r = client.post("/api/sync", json={"invoices": [self._stale(_payBase=self.PAID_AT)]})
        assert r.status_code == 200
        row = paid.upserts["invoices"][0]
        assert row["status"] == "sent" and row["data"]["status"] == "sent"
        assert not any(k in row["data"] for k in self.PAID_KEYS)
        assert "_payBase" not in row["data"]                        # wire-only
        assert r.json()["kept_paid"] == []

    def test_naming_an_older_payment_does_not_undo_this_one(self, client, paid, as_user_a):
        r = client.post("/api/sync", json={"invoices": [self._stale(_payBase="2026-11-01T12:00:00.000Z")]})
        row = paid.upserts["invoices"][0]
        assert row["status"] == "paid" and "_payBase" not in row["data"]
        assert len(r.json()["kept_paid"]) == 1

    def test_an_edit_of_a_paid_invoice_is_stored_as_sent(self, client, paid, as_user_a):
        rec = dict(self.PAID, notes="thank you", paidAt="2026-11-13T12:00:00.000Z", receiptSentVia="text")
        r = client.post("/api/sync", json={"invoices": [rec]})
        row = paid.upserts["invoices"][0]
        assert row["data"] == rec and row["status"] == "paid"
        assert r.json()["kept_paid"] == []


    def test_only_the_stale_record_in_a_save_is_changed(self, client, paid, as_user_a):
        r = client.post("/api/sync", json={"invoices": [self._stale(), {"id": "inv9", "status": "sent", "notes": "new"}]})
        rows = {x["id"]: x for x in paid.upserts["invoices"]}
        assert rows["inv1"]["status"] == "paid" and rows["inv9"]["status"] == "sent"
        assert [k["id"] for k in r.json()["kept_paid"]] == ["inv1"]

    def test_someone_elses_paid_invoice_is_still_refused_not_merged(self, client, fake_db, as_user_a):
        """."""
        fake_db.project_selects = True
        fake_db.rows["invoices"] = [{"id": "inv1", "user_id": USER_B, "org_id": None, "status": "paid", "data": dict(self.PAID)}]
        r = client.post("/api/sync", json={"invoices": [self._stale()]})
        assert fake_db.upserts.get("invoices") is None
        assert any(x.get("id") == "inv1" for x in r.json()["rejected"]) and r.json()["kept_paid"] == []

    def test_teammates_are_sent_what_was_stored(self, client, paid, as_user_a, monkeypatch):
        _use_org({"id": ORG_ID, "owner_user_id": USER_A, "plan": "pro", "stripe_subscription_status": "active"})
        paid.rows["invoices"][0]["org_id"] = ORG_ID
        sent = []
        monkeypatch.setattr(main, "_broadcast_org_changes", lambda org_id, changes, by: sent.extend(changes))
        r = client.post("/api/sync", json={"invoices": [self._stale(), self._stale(id="inv7", _payBase="x")]})
        assert r.status_code == 200
        inv = [c for c in sent if c[0] == "invoices"]
        assert len(inv) == 1 and inv[0][1] == "upsert"
        by_id = {x["id"]: x for x in inv[0][2]}
        assert by_id["inv1"]["status"] == "paid" and by_id["inv1"]["paidAt"] == self.PAID_AT     # not the stale copy
        assert by_id["inv1"]["notes"] == "edited on the phone"
        assert all("_payBase" not in x for x in by_id.values())


    # ── PUT /api/invoices/{id}: no app traffic, but callable with a login ──────

    UUID_BODY_ID = "dddddddd-dddd-dddd-dddd-dddddddddddd"

    def test_the_update_route_keeps_the_payment_too(self, client, paid, as_user_a):
        r = client.put("/api/invoices/inv1", json={"id": self.UUID_BODY_ID, "status": "sent", "notes": "by PUT"})
        assert r.status_code == 200
        row = paid.upserts["invoices"][-1]
        assert row["status"] == "paid" and row["data"]["status"] == "paid"
        assert row["data"]["paidAt"] == self.PAID_AT and row["data"]["notes"] == "by PUT"

    def test_the_update_route_lets_a_copy_that_knew_unpay(self, client, paid, as_user_a):
        r = client.put("/api/invoices/inv1", json={"id": self.UUID_BODY_ID, "status": "sent", "_payBase": self.PAID_AT})
        assert r.status_code == 200
        row = paid.upserts["invoices"][-1]
        assert row["status"] == "sent" and "paidAt" not in row["data"] and "_payBase" not in row["data"]

    # ── The stored record is read only where a payment is at stake ───────────

    @pytest.fixture
    def reads(self, monkeypatch):
        seen = []
        real = _FakeQuery.execute

        def spy(query):
            if query._op == "select" and query._table == "invoices":
                seen.append(tuple(query._cols or ()))
            return real(query)
        monkeypatch.setattr(_FakeQuery, "execute", spy)
        return seen

    def test_an_ordinary_save_does_not_read_any_stored_record(self, client, paid, as_user_a, reads):
        """Edits of a paid invoice that stays paid, and saves of unpaid ones: the lookup is what it was before."""
        paid.rows["invoices"].append({"id": "inv2", "user_id": USER_A, "org_id": None, "status": "sent", "data": {"id": "inv2", "status": "sent"}})
        client.post("/api/sync", json={"invoices": [dict(self.PAID, notes="still paid"), {"id": "inv2", "status": "past-due"}, {"id": "new1", "status": "draft"}]})
        assert len(reads) == 1 and "data" not in reads[0]
        assert [x["status"] for x in paid.upserts["invoices"]] == ["paid", "past-due", "draft"]

    def test_only_the_paid_row_sent_as_unpaid_has_its_record_read(self, client, paid, as_user_a, reads):
        paid.rows["invoices"].append({"id": "inv2", "user_id": USER_A, "org_id": None, "status": "sent", "data": {"id": "inv2", "status": "sent", "big": "x" * 1000}})
        client.post("/api/sync", json={"invoices": [self._stale(), {"id": "inv2", "status": "past-due"}]})
        assert len(reads) == 2 and "data" not in reads[0] and reads[1] == ("id", "data")
        rows = {x["id"]: x for x in paid.upserts["invoices"]}
        assert rows["inv1"]["status"] == "paid" and rows["inv1"]["data"]["paidAt"] == self.PAID_AT

    def test_a_failed_read_of_the_stored_record_writes_nothing(self, client, paid, as_user_a, monkeypatch):
        """Fail closed: without the stored record the rule cannot run, so the invoices are not written at all."""
        real = _FakeQuery.execute

        def flaky(query):
            if query._op == "select" and query._table == "invoices" and tuple(query._cols or ()) == ("id", "data"):
                raise RuntimeError("database unavailable")
            return real(query)
        monkeypatch.setattr(_FakeQuery, "execute", flaky)
        r = client.post("/api/sync", json={"invoices": [self._stale()]})
        assert r.status_code == 200 and paid.upserts.get("invoices") is None
        assert any("retry automatically" in (x.get("reason") or "") for x in r.json()["rejected"])

    # ── POST /api/invoices: an upsert by id, with no app traffic ─────────────

    def test_the_create_route_keeps_the_payment_too(self, client, paid, as_user_a):
        paid.rows["invoices"][0]["id"] = self.UUID_BODY_ID
        r = client.post("/api/invoices", json={"id": self.UUID_BODY_ID, "status": "sent", "notes": "by POST", "_payBase": "wrong"})
        assert r.status_code == 200
        row = paid.upserts["invoices"][-1]
        assert row["status"] == "paid" and row["data"]["paidAt"] == self.PAID_AT and row["data"]["notes"] == "by POST"
        assert "_payBase" not in row["data"] and row["user_id"] == USER_A

    def test_the_create_route_lets_a_copy_that_knew_unpay(self, client, paid, as_user_a):
        paid.rows["invoices"][0]["id"] = self.UUID_BODY_ID
        r = client.post("/api/invoices", json={"id": self.UUID_BODY_ID, "status": "sent", "_payBase": self.PAID_AT})
        assert r.status_code == 200
        row = paid.upserts["invoices"][-1]
        assert row["status"] == "sent" and "paidAt" not in row["data"]

    def test_the_create_route_cannot_take_over_someone_elses_invoice(self, client, fake_db, as_user_a):
        """It upserted by id with the caller's user id: whoever sent an existing id became its owner."""
        try: main.limiter.reset()
        except Exception: pass
        fake_db.rows["invoices"] = [{"id": self.UUID_BODY_ID, "user_id": USER_B, "org_id": None, "status": "paid", "data": dict(self.PAID)}]
        r = client.post("/api/invoices", json={"id": self.UUID_BODY_ID, "status": "sent"})
        assert r.status_code == 403
        assert fake_db.upserts.get("invoices") is None
        assert self.PAID_AT not in r.text                       # nothing of the other tenant's payment comes back

    def test_the_create_route_still_creates_a_new_invoice_for_the_caller(self, client, fake_db, as_user_a):
        try: main.limiter.reset()
        except Exception: pass
        r = client.post("/api/invoices", json={"id": self.UUID_BODY_ID, "status": "draft", "_payBase": "left over"})
        assert r.status_code == 200
        row = fake_db.upserts["invoices"][-1]
        assert row["user_id"] == USER_A and row["org_id"] is None and row["status"] == "draft" and "_payBase" not in row["data"]

    # ── The status column is the authority for "paid" ────────────────────────

    def test_a_paid_column_with_a_record_that_lags_behind_is_still_protected(self, client, fake_db, as_user_a):
        """A payment landing while another route is between its read and its write leaves column paid, record sent."""
        try: main.limiter.reset()
        except Exception: pass
        fake_db.project_selects = True
        fake_db.rows["invoices"] = [{"id": "inv1", "user_id": USER_A, "org_id": None, "status": "paid", "data": {"id": "inv1", "status": "sent", "notes": "old"}}]
        r = client.post("/api/sync", json={"invoices": [self._stale()]})
        row = fake_db.upserts["invoices"][0]
        assert row["status"] == "paid" and row["data"]["status"] == "paid" and row["data"]["notes"] == "edited on the phone"
        assert [k["id"] for k in r.json()["kept_paid"]] == ["inv1"]
        # the stored record has no paid date, so it is named by the word "paid"
        r2 = client.post("/api/sync", json={"invoices": [self._stale(_payBase="paid")]})
        assert fake_db.upserts["invoices"][-1]["status"] == "sent" and r2.json()["kept_paid"] == []

    def test_a_stored_record_that_does_not_come_back_is_not_written(self, client, paid, as_user_a, monkeypatch):
        """Deleted between the two reads, or a short answer: without the stored record the rule cannot run for that invoice."""
        real = _FakeQuery.execute

        def short(query):
            if query._op == "select" and query._table == "invoices" and tuple(query._cols or ()) == ("id", "data"):
                return _FakeResult([])
            return real(query)
        monkeypatch.setattr(_FakeQuery, "execute", short)
        r = client.post("/api/sync", json={"invoices": [self._stale(), {"id": "inv9", "status": "sent", "notes": "new"}]})
        assert r.status_code == 200
        assert [x["id"] for x in paid.upserts["invoices"]] == ["inv9"]                 # the other invoice is saved
        rej = [x for x in r.json()["rejected"] if x.get("id") == "inv1"]
        assert len(rej) == 1 and "retry automatically" in rej[0]["reason"]
        assert r.json()["kept_paid"] == []


class TestJobSaveMerge:
    """A job save applies only what that device changed (job_merge.py, 2026-11-27).

    A copy as old as an open workspace used to replace the stored job and
    remove what another device had added (an approved plan's phases, a
    teammate's inspection). These pin where the merge is applied: the stored
    record is read only for a save that names its changes, the answer hands the
    merged copy back, the wire field is never stored, and ownership still wins.
    """

    STORED = {"id": "job1", "jobNum": 7, "title": "Kitchen", "status": "upcoming",
              "phases": [{"id": "p1", "name": "Demo"}, {"id": "pc", "name": "Rough plumbing"}],
              "inspections": [{"id": "i1", "type": "plumbing"}]}

    @pytest.fixture
    def stored(self, fake_db):
        try: main.limiter.reset()
        except Exception: pass
        fake_db.project_selects = True
        fake_db.rows["jobs"] = [{"id": "job1", "user_id": USER_A, "org_id": None, "status": "upcoming",
                                 "job_num": 7, "data": dict(self.STORED)}]
        return fake_db

    def _old_copy(self, **over):
        rec = {"id": "job1", "jobNum": 7, "title": "Kitchen remodel", "status": "upcoming",
               "phases": [{"id": "p1", "name": "Demo"}], "inspections": []}
        rec.update(over)
        return rec

    def test_a_save_that_names_its_changes_keeps_what_another_device_added(self, client, stored, as_user_a):
        rec = self._old_copy(_jobDiff={"v": 1, "keys": ["title"], "rows": {}})
        r = client.post("/api/sync", json={"jobs": [rec]})
        assert r.status_code == 200
        row = stored.upserts["jobs"][0]
        assert row["data"]["title"] == "Kitchen remodel"
        assert [p["id"] for p in row["data"]["phases"]] == ["p1", "pc"]
        assert row["data"]["inspections"] == [{"id": "i1", "type": "plumbing"}]
        assert "_jobDiff" not in row["data"]
        body = r.json()
        assert [j["id"] for j in body["merged_jobs"]] == ["job1"]
        assert "_jobDiff" not in body["merged_jobs"][0]

    def test_a_save_without_it_is_stored_as_sent(self, client, stored, as_user_a):
        r = client.post("/api/sync", json={"jobs": [self._old_copy()]})
        assert r.status_code == 200
        row = stored.upserts["jobs"][0]
        assert [p["id"] for p in row["data"]["phases"]] == ["p1"]
        assert r.json()["merged_jobs"] == []

    def test_a_save_that_matches_the_stored_job_is_not_reported_as_merged(self, client, stored, as_user_a):
        rec = dict(self.STORED, title="Kitchen remodel", _jobDiff={"v": 1, "keys": ["title"], "rows": {}})
        r = client.post("/api/sync", json={"jobs": [rec]})
        assert r.json()["merged_jobs"] == []
        assert stored.upserts["jobs"][0]["data"]["title"] == "Kitchen remodel"

    def test_a_new_job_with_a_diff_is_stored_as_sent_without_it(self, client, fake_db, as_user_a):
        fake_db.project_selects = True
        rec = {"id": "job9", "title": "New", "phases": [], "_jobDiff": {"v": 1, "keys": ["title"], "rows": {}}}
        r = client.post("/api/sync", json={"jobs": [rec]})
        assert r.status_code == 200
        row = fake_db.upserts["jobs"][0]
        assert row["data"] == {"id": "job9", "title": "New", "phases": []}

    def test_someone_elses_job_is_still_refused_not_merged(self, client, fake_db, as_user_a):
        fake_db.project_selects = True
        fake_db.rows["jobs"] = [{"id": "job1", "user_id": USER_B, "org_id": None, "status": "upcoming", "data": dict(self.STORED)}]
        rec = self._old_copy(_jobDiff={"v": 1, "keys": ["title"], "rows": {}})
        r = client.post("/api/sync", json={"jobs": [rec]})
        assert fake_db.upserts.get("jobs") is None
        assert r.json()["merged_jobs"] == []

    def _team_job(self, fake_db, owner):
        fake_db.project_selects = True
        fake_db.rows["jobs"] = [{"id": "job1", "user_id": owner, "org_id": "org-t", "status": "upcoming",
                                 "job_num": 7, "data": dict(self.STORED)}]
        _use_org({"id": "org-t", "owner_user_id": USER_B, "plan": "pro"})

    @pytest.mark.parametrize("sees,listed", [(True, ["job1"]), (False, [])])
    def test_a_teammates_merged_job_comes_back_only_to_someone_who_may_view_jobs(self, client, fake_db, as_user_a, monkeypatch, sees, listed):
        self._team_job(fake_db, USER_B)
        monkeypatch.setattr(main, "_can_access", lambda u, o, d, a: (d, a) == ("jobs", "edit") or ((d, a) == ("jobs", "view") and sees))
        r = client.post("/api/sync", json={"jobs": [self._old_copy(_jobDiff={"v": 1, "keys": ["title"], "rows": {}})]})
        assert r.status_code == 200
        assert [j["id"] for j in r.json()["merged_jobs"]] == listed
        assert [p["id"] for p in fake_db.upserts["jobs"][0]["data"]["phases"]] == ["p1", "pc"]   # merged either way

    def test_ones_own_job_comes_back_with_edit_alone(self, client, fake_db, as_user_a, monkeypatch):
        self._team_job(fake_db, USER_A)
        monkeypatch.setattr(main, "_can_access", lambda u, o, d, a: (d, a) == ("jobs", "edit"))
        r = client.post("/api/sync", json={"jobs": [self._old_copy(_jobDiff={"v": 1, "keys": ["title"], "rows": {}})]})
        assert [j["id"] for j in r.json()["merged_jobs"]] == ["job1"]

    def test_the_job_routes_never_store_the_wire_field(self, client, fake_db, as_user_a):
        fake_db.project_selects = True
        r = client.put("/api/jobs/job5", json={"id": "job5", "title": "x", "_jobDiff": {"v": 1, "keys": [], "rows": {}}})
        assert r.status_code in (200, 422)
        for row in (fake_db.upserts.get("jobs") or []):
            assert "_jobDiff" not in row["data"]


class TestARecordNumberIsGivenOutOnce:
    """
    """

    ORG = {"id": "org-1", "owner_user_id": USER_A, "plan": "pro"}

    @pytest.fixture
    def db(self, fake_db):
        try: main.limiter.reset()
        except Exception: pass
        # As PostgREST answers: only the selected columns, so a read that
        # forgets the number column fails here instead of passing by accident.
        fake_db.project_selects = True
        fake_db.rows["invoices"] = [
            {"id": "inv-a", "user_id": USER_A, "org_id": None, "status": "sent", "invoice_num": 12, "data": {"id": "inv-a", "invoiceNum": 12, "status": "sent"}},
            {"id": "inv-b", "user_id": USER_A, "org_id": None, "status": "draft", "invoice_num": 14, "data": {"id": "inv-b", "invoiceNum": 14, "status": "draft"}},
        ]
        return fake_db

    def _new(self, num, rec_id="inv-new", **over):
        rec = {"id": rec_id, "invoiceNum": num, "status": "draft", "subject": "Deck"}
        rec.update(over)
        return rec

    def test_a_new_record_with_a_free_number_is_stored_as_sent(self, client, db, as_user_a):
        r = client.post("/api/sync", json={"invoices": [self._new(15)]})
        row = db.upserts["invoices"][0]
        assert row["invoice_num"] == 15 and row["data"]["invoiceNum"] == 15
        assert r.json()["renumbered"] == [] and r.json()["rejected"] == []

    def test_a_new_record_whose_number_is_taken_gets_the_next_one(self, client, db, as_user_a):
        r = client.post("/api/sync", json={"invoices": [self._new(12)]})
        row = db.upserts["invoices"][0]
        assert row["invoice_num"] == 15                              # the typed column
        assert row["data"]["invoiceNum"] == 15                       # and the record
        assert row["data"]["subject"] == "Deck"                      # nothing else is touched
        body = r.json()
        assert body["renumbered"] == [{"id": "inv-new", "from": 12, "to": 15, "entity": "invoices"}]
        assert body["rejected"] == [] and body["synced"]["invoices"] == 1

    def test_a_stored_number_never_changes(self, client, db, as_user_a):
        """A copy that carries another number for a stored record cannot move it."""
        r = client.post("/api/sync", json={"invoices": [{"id": "inv-a", "invoiceNum": 99, "status": "sent", "subject": "edited"}]})
        row = db.upserts["invoices"][0]
        assert row["invoice_num"] == 12 and row["data"]["invoiceNum"] == 12
        assert row["data"]["subject"] == "edited"
        assert r.json()["renumbered"] == [{"id": "inv-a", "from": 99, "to": 12, "entity": "invoices"}]

    def test_records_that_already_share_a_number_are_left_alone(self, client, db, as_user_a):
        db.rows["invoices"].append({"id": "inv-c", "user_id": USER_A, "org_id": None, "status": "paid", "invoice_num": 12, "data": {"id": "inv-c", "invoiceNum": 12}})
        r = client.post("/api/sync", json={"invoices": [{"id": "inv-a", "invoiceNum": 12, "status": "sent"}, {"id": "inv-c", "invoiceNum": 12, "status": "paid"}]})
        assert [(x["id"], x["invoice_num"]) for x in db.upserts["invoices"]] == [("inv-a", 12), ("inv-c", 12)]
        assert r.json()["renumbered"] == []

    def test_an_ordinary_save_reads_no_numbers(self, client, db, as_user_a, monkeypatch):
        """Only a request that holds a NEW numbered record reads the company's numbers."""
        calls = []
        real = main._numbers_in_use
        monkeypatch.setattr(main, "_numbers_in_use", lambda *a, **k: (calls.append(a), real(*a, **k))[1])
        client.post("/api/sync", json={"invoices": [{"id": "inv-a", "invoiceNum": 12, "status": "sent", "subject": "x"}]})
        assert calls == []
        client.post("/api/sync", json={"invoices": [self._new(40), self._new(41, rec_id="inv-new2")]})
        assert len(calls) == 1                                       # once for the request, not once per record

    def test_two_new_records_in_one_request_cannot_share_a_number(self, client, db, as_user_a):
        r = client.post("/api/sync", json={"invoices": [self._new(20, rec_id="n1"), self._new(20, rec_id="n2"), self._new(12, rec_id="n3")]})
        assert [(x["id"], x["invoice_num"]) for x in db.upserts["invoices"]] == [("n1", 20), ("n2", 21), ("n3", 22)]
        assert [(x["id"], x["to"]) for x in r.json()["renumbered"]] == [("n2", 21), ("n3", 22)]

    def test_sample_records_neither_block_a_number_nor_raise_the_next_one(self, client, db, as_user_a):
        db.rows["invoices"].append({"id": "inv-sample-1", "user_id": USER_A, "org_id": None, "status": "sent", "invoice_num": 9901, "data": {"id": "inv-sample-1", "invoiceNum": 9901, "_sample": True}})
        r = client.post("/api/sync", json={"invoices": [self._new(12, rec_id="n1"), self._new(9901, rec_id="n2")]})
        assert [(x["id"], x["invoice_num"]) for x in db.upserts["invoices"]] == [("n1", 15), ("n2", 9901)]
        # and a sample being stored is never renumbered
        r2 = client.post("/api/sync", json={"invoices": [{"id": "inv-sample-2", "invoiceNum": 12, "_sample": True, "status": "sent"}]})
        assert db.upserts["invoices"][-1]["invoice_num"] == 12 and r2.json()["renumbered"] == []

    def test_a_record_with_no_number_is_stored_as_sent(self, client, db, as_user_a):
        r = client.post("/api/sync", json={"invoices": [{"id": "n1", "status": "draft"}, {"id": "n2", "invoiceNum": 0, "status": "draft"}]})
        assert [x["invoice_num"] for x in db.upserts["invoices"]] == [None, 0]
        assert r.json()["renumbered"] == []

    def test_a_stored_record_is_never_given_another_number(self, client, db, as_user_a, monkeypatch):
        """Also one stored WITHOUT a number: it is stored as sent, and the company's numbers are not even read."""
        calls = []
        real = main._numbers_in_use
        monkeypatch.setattr(main, "_numbers_in_use", lambda *a, **k: (calls.append(a), real(*a, **k))[1])
        db.rows["invoices"].append({"id": "inv-old", "user_id": USER_A, "org_id": None, "status": "sent", "invoice_num": None, "data": {"id": "inv-old", "invoiceNum": 12}})
        r = client.post("/api/sync", json={"invoices": [{"id": "inv-old", "invoiceNum": 12, "status": "sent", "subject": "edited"}]})
        row = db.upserts["invoices"][0]
        assert row["invoice_num"] == 12 and row["data"]["invoiceNum"] == 12 and row["data"]["subject"] == "edited"
        assert r.json()["renumbered"] == [] and r.json()["rejected"] == [] and calls == []

    def test_another_accounts_number_is_not_this_accounts(self, client, db, as_user_a):
        """No company: only the caller's own records hold numbers for them."""
        db.rows["invoices"].append({"id": "inv-theirs", "user_id": USER_B, "org_id": None, "status": "sent", "invoice_num": 50, "data": {"id": "inv-theirs", "invoiceNum": 50}})
        r = client.post("/api/sync", json={"invoices": [self._new(50)]})
        assert db.upserts["invoices"][0]["invoice_num"] == 50 and r.json()["renumbered"] == []

    def test_a_number_sent_as_text_or_with_a_decimal_point_is_still_that_number(self, client, db, as_user_a):
        r = client.post("/api/sync", json={"invoices": [self._new("12", rec_id="n1"), self._new(14.0, rec_id="n2")]})
        assert [(x["id"], x["invoice_num"]) for x in db.upserts["invoices"]] == [("n1", 15), ("n2", 16)]
        assert [(x["id"], x["from"], x["to"]) for x in r.json()["renumbered"]] == [("n1", 12, 15), ("n2", 14, 16)]

    def test_when_no_number_is_left_the_record_is_refused_not_stored_twice(self, client, db, as_user_a):
        top = main._NUMBERED and 2_147_483_647
        db.rows["invoices"].append({"id": "inv-top", "user_id": USER_A, "org_id": None, "status": "sent", "invoice_num": top, "data": {"id": "inv-top", "invoiceNum": top}})
        r = client.post("/api/sync", json={"invoices": [self._new(top, rec_id="n1"), self._new(77, rec_id="n2")]})
        assert [x["id"] for x in db.upserts["invoices"]] == ["n2"]
        rej = [x for x in r.json()["rejected"] if x.get("id") == "n1"]
        assert len(rej) == 1 and "retry automatically" not in rej[0]["reason"]      # refused for good, not queued to retry
        assert client.post("/api/invoices", json=self._body(invoiceNum=top)).status_code == 409

    def test_the_number_is_the_companys_not_what_the_member_may_view(self, client, db, as_user_a):
        """A teammate's invoice the caller cannot view still holds its number."""
        _use_org(self.ORG)
        db.rows["invoices"].append({"id": "inv-mate", "user_id": USER_B, "org_id": "org-1", "status": "sent", "invoice_num": 30, "data": {"id": "inv-mate", "invoiceNum": 30}})
        db.rows["invoices"].append({"id": "inv-other-co", "user_id": USER_B, "org_id": "org-2", "status": "sent", "invoice_num": 77, "data": {"id": "inv-other-co", "invoiceNum": 77}})
        r = client.post("/api/sync", json={"invoices": [self._new(30, rec_id="n1"), self._new(77, rec_id="n2")]})
        assert [(x["id"], x["invoice_num"]) for x in db.upserts["invoices"]] == [("n1", 31), ("n2", 77)]   # another company's 77 is not this company's
        assert [(x["id"], x["to"]) for x in r.json()["renumbered"]] == [("n1", 31)]

    def test_teammates_are_sent_what_was_stored(self, client, db, as_user_a, monkeypatch):
        _use_org(self.ORG)
        sent = []
        monkeypatch.setattr(main, "_broadcast_org_changes", lambda org_id, changes, by: sent.extend(changes))
        db.rows["quotes"] = [{"id": "q1", "user_id": USER_A, "org_id": "org-1", "status": "draft", "quote_num": 5, "data": {"id": "q1", "quoteNum": 5}}]
        db.rows["jobs"] = [{"id": "j1", "user_id": USER_A, "org_id": "org-1", "status": "upcoming", "job_num": 3, "data": {"id": "j1", "jobNum": 3}}]
        db.rows["requests"] = [{"id": "r1", "user_id": USER_A, "org_id": "org-1", "status": "new", "req_num": 8, "data": {"id": "r1", "reqNum": 8}}]
        r = client.post("/api/sync", json={
            "invoices": [self._new(12)],
            "quotes": [{"id": "q-new", "quoteNum": 5, "status": "draft"}],
            "jobs": [{"id": "j-new", "jobNum": 3, "status": "upcoming"}],
            "requests": [{"id": "r-new", "reqNum": 8, "status": "new"}],
        })
        got = {ent: [(x["id"], x.get("invoiceNum") or x.get("quoteNum") or x.get("jobNum") or x.get("reqNum")) for x in recs] for ent, _, recs in sent}
        assert got == {"invoices": [("inv-new", 15)], "quotes": [("q-new", 6)], "jobs": [("j-new", 4)], "requests": [("r-new", 9)]}
        assert sorted((x["entity"], x["to"]) for x in r.json()["renumbered"]) == [("invoices", 15), ("jobs", 4), ("quotes", 6), ("requests", 9)]
        assert db.upserts["quotes"][0]["quote_num"] == 6 and db.upserts["jobs"][0]["job_num"] == 4 and db.upserts["requests"][0]["req_num"] == 9

    def test_when_the_numbers_cannot_be_read_a_new_record_waits_and_an_edit_goes_through(self, client, db, as_user_a, monkeypatch):
        def broken(*a, **k):
            raise RuntimeError("database unavailable")
        monkeypatch.setattr(main, "_numbers_in_use", broken)
        r = client.post("/api/sync", json={"invoices": [self._new(12), {"id": "inv-a", "invoiceNum": 12, "status": "sent", "subject": "edited"}]})
        assert [x["id"] for x in db.upserts["invoices"]] == ["inv-a"]
        rej = [x for x in r.json()["rejected"] if x.get("id") == "inv-new"]
        assert len(rej) == 1 and "retry automatically" in rej[0]["reason"] and rej[0]["entity"] == "invoices"

    def test_the_payment_rule_and_the_number_rule_apply_together(self, client, db, as_user_a):
        db.rows["invoices"][0]["status"] = "paid"
        db.rows["invoices"][0]["data"] = {"id": "inv-a", "invoiceNum": 12, "status": "paid", "paidAt": "2026-11-14T18:00:00.000Z", "amountPaid": 50}
        r = client.post("/api/sync", json={"invoices": [{"id": "inv-a", "invoiceNum": 44, "status": "sent", "notes": "stale"}]})
        row = db.upserts["invoices"][0]
        assert row["status"] == "paid" and row["invoice_num"] == 12 and row["data"]["invoiceNum"] == 12 and row["data"]["notes"] == "stale"
        assert [k["id"] for k in r.json()["kept_paid"]] == ["inv-a"] and [k["to"] for k in r.json()["renumbered"]] == [12]

    # ── the single-record routes ────────────────────────────────────────────

    NEW_ID = "44444444-4444-4444-8444-444444444444"

    def _body(self, **over):
        b = {"id": self.NEW_ID, "invoiceNum": 12, "status": "draft", "subject": "Deck"}
        b.update(over)
        return b

    def test_post_and_put_of_an_invoice_settle_the_number(self, client, db, as_user_a):
        r = client.post("/api/invoices", json=self._body())
        assert r.status_code == 200, r.text
        row = db.upserts["invoices"][0]
        assert row["invoice_num"] == 15 and row["data"]["invoiceNum"] == 15 and row["data"]["id"] == self.NEW_ID
        # stored now: a later PUT that carries another number cannot move it
        db.rows["invoices"].append({"id": self.NEW_ID, "user_id": USER_A, "org_id": None, "status": "draft", "invoice_num": 15, "data": dict(row["data"])})
        r2 = client.put("/api/invoices/" + self.NEW_ID, json=self._body(invoiceNum=3))
        assert r2.status_code == 200, r2.text
        assert db.upserts["invoices"][-1]["invoice_num"] == 15 and db.upserts["invoices"][-1]["data"]["invoiceNum"] == 15

    @pytest.mark.parametrize("path,table,key,col,status", [
        ("/api/quotes", "quotes", "quoteNum", "quote_num", "draft"),
        ("/api/jobs", "jobs", "jobNum", "job_num", "upcoming"),
        ("/api/requests", "requests", "reqNum", "req_num", "new"),
    ])
    def test_post_and_put_of_the_other_three_settle_the_number(self, client, db, as_user_a, path, table, key, col, status):
        held = "55555555-5555-4555-8555-555555555555"
        db.rows[table] = [{"id": held, "user_id": USER_A, "org_id": None, "status": status, col: 7, "public_token": "t" * 64, "data": {"id": held, key: 7}}]
        r = client.post(path, json={"id": self.NEW_ID, key: 7, "status": status, "title": "x"})
        assert r.status_code == 200, r.text
        assert db.upserts[table][0][col] == 8 and db.upserts[table][0]["data"][key] == 8
        r2 = client.put(path + "/" + held, json={"id": held, key: 99, "status": status, "title": "x"})
        assert r2.status_code == 200, r2.text
        assert db.upserts[table][-1][col] == 7 and db.upserts[table][-1]["data"][key] == 7

    @pytest.mark.parametrize("path,table,status", [("/api/quotes", "quotes", "draft"), ("/api/jobs", "jobs", "upcoming"), ("/api/requests", "requests", "new")])
    def test_a_create_route_cannot_take_over_another_accounts_record(self, client, db, as_user_a, path, table, status):
        """."""
        theirs = "66666666-6666-4666-8666-666666666666"
        db.rows[table] = [{"id": theirs, "user_id": USER_B, "org_id": None, "status": status, "data": {"id": theirs}}]
        r = client.post(path, json={"id": theirs, "status": status, "title": "mine now"})
        assert r.status_code == 403
        assert table not in db.upserts

    def test_a_create_route_keeps_the_owner_and_the_link_of_a_teammates_quote(self, client, db, as_user_a):
        _use_org(self.ORG)
        mates = "77777777-7777-4777-8777-777777777777"
        db.rows["quotes"] = [{"id": mates, "user_id": USER_B, "org_id": "org-1", "status": "draft", "quote_num": 4, "public_token": "a" * 64, "data": {"id": mates, "quoteNum": 4}}]
        r = client.post("/api/quotes", json={"id": mates, "quoteNum": 4, "status": "draft", "title": "edited"})
        assert r.status_code == 200, r.text
        row = db.upserts["quotes"][0]
        assert row["user_id"] == USER_B and row["org_id"] == "org-1" and row["public_token"] == "a" * 64 and row["quote_num"] == 4

    def test_a_single_record_route_answers_503_when_the_numbers_cannot_be_read(self, client, db, as_user_a, monkeypatch):
        def broken(*a, **k):
            raise RuntimeError("database unavailable")
        monkeypatch.setattr(main, "_numbers_in_use", broken)
        r = client.post("/api/invoices", json=self._body())
        assert r.status_code == 503 and "invoices" not in db.upserts
        # a record that is already stored needs no such read, numbered or not
        for num in (15, None):
            db.rows["invoices"] = [{"id": self.NEW_ID, "user_id": USER_A, "org_id": None, "status": "draft", "invoice_num": num, "data": {"id": self.NEW_ID}}]
            assert client.put("/api/invoices/" + self.NEW_ID, json=self._body(invoiceNum=12)).status_code == 200
        assert [x["invoice_num"] for x in db.upserts["invoices"]] == [15, 12]


class TestFileRoutesCheckTheRecord:
    ORG = {"id": ORG_ID, "owner_user_id": USER_B, "plan": "pro", "stripe_subscription_status": "active"}
    P = "org-" + ORG_ID

    # route base, upload body, a path of the right shape, its table's domain
    TRIOS = {
        "photos":   ("/api/jobs/photos", {"job_id": "job1", "photo_id": "p1", "file_name": "a.jpg"},
                     P + "/job-photos/job1/p1/a.jpg", "jobs"),
        "projdocs": ("/api/projectdocs/files", {"job_id": "job1", "doc_id": "d1", "file_id": "f1", "file_name": "a.pdf", "mime_type": "application/pdf"},
                     P + "/project-doc-files/job1/d1/f1/a.pdf", "jobs"),
        "punch":    ("/api/punch/files", {"job_id": "job1", "item_id": "i1", "file_id": "f1", "file_name": "a.jpg", "mime_type": "image/jpeg"},
                     P + "/punch-files/job1/i1/f1/a.jpg", "jobs"),
        "jobatt":   ("/api/attachments/files", {"kind": "job", "record_id": "job1", "file_id": "f1", "file_name": "a.pdf", "mime_type": "application/pdf"},
                     P + "/record-files/job/job1/f1/a.pdf", "jobs"),
        "invatt":   ("/api/attachments/files", {"kind": "invoice", "record_id": "inv1", "file_id": "f1", "file_name": "a.pdf", "mime_type": "application/pdf"},
                     P + "/record-files/invoice/inv1/f1/a.pdf", "invoices"),
        "receipts": ("/api/expenses/receipts", {"expense_id": "exp1", "file_id": "f1", "file_name": "r.jpg", "mime_type": "image/jpeg"},
                     P + "/expense-receipts/exp1/f1/r.jpg", "expenses"),
        "quotes":   ("/api/quotes/files", {"quote_id": "q1", "kind": "attachments", "file_id": "f1", "file_name": "a.pdf", "mime_type": "application/pdf"},
                     P + "/quote-files/q1/attachments/f1/a.pdf", "quotes"),
        "requests": ("/api/requests/files", {"request_id": "r1", "kind": "images", "file_id": "f1", "file_name": "a.jpg", "mime_type": "image/jpeg"},
                     P + "/request-files/r1/images/f1/a.jpg", "requests"),
    }

    @pytest.fixture
    def env(self, monkeypatch, fake_db, as_user_a, limiter_off):
        state = {"perms": {}, "asked": [], "signed": [], "removed": [], "fail_read": False}

        class _Bucket:
            def create_signed_upload_url(self, path):
                state["asked"].append(path)
                return {"signedURL": "https://storage.example/upload?p=" + path}
            def create_signed_url(self, path, ttl):
                state["signed"].append(path)
                return {"signedURL": "https://storage.example/get?p=" + path}
            def remove(self, paths):
                state["removed"].extend(paths)
            def upload(self, *a, **k):
                return {}

        class _Storage:
            def from_(self, bucket):
                return _Bucket()

        fake_db.storage = _Storage()
        monkeypatch.setattr(main, "_normalize_storage_url", lambda u: u)
        monkeypatch.setattr(main, "_member_permissions", lambda uid, org: state["perms"])
        real_table = fake_db.table
        def table(name):
            if state["fail_read"] and name in ("jobs", "invoices", "expenses", "quotes", "requests"):
                raise RuntimeError("db down")
            return real_table(name)
        monkeypatch.setattr(fake_db, "table", table)
        _use_org(self.ORG)
        state["db"] = fake_db
        return state

    def _call(self, client, trio, action):
        base, body, path, _ = self.TRIOS[trio]
        if action == "upload":
            return client.post(base + "/upload-url", json=body)
        return client.post(base + ("/download-url" if action == "download" else "/delete"), json={"storage_path": path})

    def _did(self, env, action):
        return {"upload": env["asked"], "download": env["signed"], "delete": env["removed"]}[action]

    @pytest.mark.parametrize("trio", list(TRIOS))
    @pytest.mark.parametrize("action", ["upload", "delete"])
    def test_without_edit_nothing_is_uploaded_or_deleted(self, client, env, trio, action):
        dom = self.TRIOS[trio][3]
        env["perms"] = {dom: {"view": True, "edit": False}}
        r = self._call(client, trio, action)
        assert r.status_code == 403, r.text
        assert self._did(env, action) == []

    @pytest.mark.parametrize("trio", list(TRIOS))
    @pytest.mark.parametrize("action", ["upload", "download", "delete"])
    def test_with_edit_everything_works(self, client, env, trio, action):
        dom = self.TRIOS[trio][3]
        env["perms"] = {dom: {"view": True, "edit": True}}
        r = self._call(client, trio, action)
        assert r.status_code == 200, r.text
        assert len(self._did(env, action)) == 1

    @pytest.mark.parametrize("trio", list(TRIOS))
    def test_view_alone_opens_a_file(self, client, env, trio):
        env["perms"] = {self.TRIOS[trio][3]: {"view": True, "edit": False}}
        assert self._call(client, trio, "download").status_code == 200

    @pytest.mark.parametrize("trio", list(TRIOS))
    def test_edit_alone_opens_a_file_it_could_upload(self, client, env, trio):
        # Upload and download must agree, or the upload queue loops on the file.
        env["perms"] = {self.TRIOS[trio][3]: {"view": False, "edit": True}}
        assert self._call(client, trio, "download").status_code == 200

    @pytest.mark.parametrize("trio", list(TRIOS))
    def test_neither_view_nor_edit_is_403_not_404(self, client, env, trio):
        env["perms"] = {}
        r = self._call(client, trio, "download")
        assert r.status_code == 403
        assert env["signed"] == []

    def test_the_caller_s_own_record_opens_without_view(self, client, env):
        env["perms"] = {}
        env["db"].rows["jobs"] = [{"id": "job1", "user_id": USER_A, "org_id": ORG_ID}]
        assert self._call(client, "photos", "download").status_code == 200
        env["db"].rows["jobs"] = [{"id": "job1", "user_id": USER_B, "org_id": ORG_ID}]
        assert self._call(client, "photos", "download").status_code == 403

    def test_a_failed_read_is_503_and_signs_nothing(self, client, env):
        env["perms"] = {}
        env["fail_read"] = True
        assert self._call(client, "photos", "download").status_code == 503
        assert env["signed"] == []

    def test_upload_and_delete_read_no_row(self, client, env):
        # The rule is the domain permission, as /api/sync's per-list gate: a new
        # expense's receipt uploads before the expense is saved.
        env["perms"] = {"expenses": {"view": True, "edit": True}}
        env["fail_read"] = True
        assert self._call(client, "receipts", "upload").status_code == 200
        assert self._call(client, "receipts", "delete").status_code == 200

    @pytest.mark.parametrize("trio", list(TRIOS))
    @pytest.mark.parametrize("action", ["upload", "download", "delete"])
    def test_the_owner_passes(self, client, env, trio, action):
        _use_org(dict(self.ORG, owner_user_id=USER_A))
        env["perms"] = {}
        assert self._call(client, trio, action).status_code == 200

    def test_a_solo_account_passes(self, client, env):
        _use_org(None)
        r = client.post("/api/jobs/photos/delete", json={"storage_path": "user-" + USER_A + "/job-photos/job1/p1/a.jpg"})
        assert r.status_code == 200 and env["removed"]

    @pytest.mark.parametrize("action", ["upload", "download", "delete"])
    def test_a_board_task_file_is_open_to_every_member(self, client, env, action):
        env["perms"] = {}
        if action == "upload":
            r = client.post("/api/attachments/files/upload-url", json={"kind": "task", "record_id": "t1", "file_id": "f1", "file_name": "a.pdf", "mime_type": "application/pdf"})
        else:
            r = client.post("/api/attachments/files/" + ("download-url" if action == "download" else "delete"),
                            json={"storage_path": self.P + "/record-files/task/t1/f1/a.pdf"})
        assert r.status_code == 200, r.text

    def test_an_older_receipt_path_still_deletes(self, client, env):
        env["perms"] = {"expenses": {"view": True, "edit": True}}
        r = client.post("/api/expenses/receipts/delete", json={"storage_path": self.P + "/expense-receipts/exp1/r.jpg"})
        assert r.status_code == 200 and env["removed"] == [self.P + "/expense-receipts/exp1/r.jpg"]

    @pytest.mark.parametrize("path", [
        P + "/job-photos/job1/a.jpg",                    # a segment short: no record id to check
        P + "/job-photos/job1/p1/x/a.jpg",               # a segment long
        P + "/job-photos//p1/a.jpg",                     # empty id
        P + "/job-photos/job 1/p1/a.jpg",                # not an id
        P + "/job-photos/job1/p1/.",                     # dot name
        P + "/job-photos/job1/p1/a\\b.jpg",              # backslash
    ])
    def test_a_path_of_any_other_shape_is_refused_before_storage(self, client, env, path):
        env["perms"] = {"jobs": {"view": True, "edit": True}}
        r = client.post("/api/jobs/photos/delete", json={"storage_path": path})
        assert r.status_code in (403, 422)
        assert env["removed"] == []

    def test_a_kind_the_routes_do_not_build_is_refused(self, client, env):
        env["perms"] = {"jobs": {"view": True, "edit": True}, "invoices": {"view": True, "edit": True}}
        r = client.post("/api/attachments/files/delete", json={"storage_path": self.P + "/record-files/tax/x1/f1/a.pdf"})
        assert r.status_code == 403 and env["removed"] == []
        r = client.post("/api/quotes/files/delete", json={"storage_path": self.P + "/quote-files/q1/secrets/f1/a.pdf"})
        assert r.status_code == 403 and env["removed"] == []

    def test_the_invoice_file_follows_invoices_not_jobs(self, client, env):
        env["perms"] = {"jobs": {"view": True, "edit": True}, "invoices": {"view": True, "edit": False}}
        assert self._call(client, "invatt", "delete").status_code == 403
        assert self._call(client, "jobatt", "delete").status_code == 200

    def test_a_foreign_prefix_is_still_refused_first(self, client, env):
        env["perms"] = {"jobs": {"view": True, "edit": True}}
        r = client.post("/api/jobs/photos/delete", json={"storage_path": "org-other/job-photos/job1/p1/a.jpg"})
        assert r.status_code == 403 and env["removed"] == []

    @pytest.mark.parametrize("trio", list(TRIOS))
    @pytest.mark.parametrize("name", ["Foto del baño (2).JPG", "plan..v2.pdf", "a", "...x.pdf", "Screenshot 2026-11-20 at 9.41.03 AM.png"])
    def test_every_path_an_upload_builds_opens_and_deletes(self, client, env, trio, name):
        # Upload and download must agree on every path the app is given, or the
        # upload queue loops on that file and holds every file behind it.
        base, body, _, dom = self.TRIOS[trio]
        env["perms"] = {dom: {"view": True, "edit": True}}
        up = client.post(base + "/upload-url", json=dict(body, file_name=name))
        assert up.status_code == 200, up.text
        path = up.json()["storage_path"]
        assert ".." not in path, path
        assert client.post(base + "/download-url", json={"storage_path": path}).status_code == 200, path
        assert client.post(base + "/delete", json={"storage_path": path}).status_code == 200, path


