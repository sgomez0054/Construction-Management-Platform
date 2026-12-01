"""

Before this run, apiCall treated every 401 as logout, and logout wipes every local
record, unsaved work included. The login token lasts an hour while the Supabase
session behind it does not expire, so an app back from the background was logged out
whenever the token had run out.

Now a 401 is refreshed through the Supabase client and the request retried once.
"Couldn't refresh right now" is never "the session is dead". A session that really
ended keeps the account's records on the device when work is unsaved. A user-chosen
logout or reset warns first.

"""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from page_helpers import DASHBOARD as _REPO_DASHBOARD, _extract

DASHBOARD = Path(os.environ.get("CMP_DASHBOARD") or _REPO_DASHBOARD)
LOGIN = DASHBOARD.parent / "login.html"

VARS = ["_authRefreshP", "_authLastOkAt", "_authLaterUntil", "_authTroubleAt", "_sessionEndedOnce", "_logoutInFlight"]
FUNCTIONS = ["_jwtExpMs", "_sameAuthUser", "_adoptAuthSession", "_withTimeout", "_authToken", "_classifyRefresh",
             "_refreshAuthOnce", "_authTroubleToast", "_sessionEnded", "_confirmIfUnsaved",
             "_isAppOwnedStorageKey", "_clearAppStorage", "doLogout", "apiCall"]

PRELUDE = """
function __mkStore(seed) {
  var m = Object.assign({}, seed || {});
  return { get length() { return Object.keys(m).length; }, key: function(i) { return Object.keys(m)[i]; },
    getItem: function(k) { return Object.prototype.hasOwnProperty.call(m, k) ? m[k] : null; },
    setItem: function(k, v) { m[k] = String(v); }, removeItem: function(k) { delete m[k]; }, __m: m };
}
var localStorage = __mkStore(__SEED__), sessionStorage = __mkStore({});
var USER_NS = 'u_qa_example_com__';
var API_URL = 'http://api';
function __jwt(expSecFromNow) { return 'h.' + Buffer.from(JSON.stringify({ exp: Math.floor(Date.now() / 1000) + expSecFromNow })).toString('base64') + '.s'; }
var CURRENT_USER = { email: 'qa@example.com', user_id: 'uid-1', access_token: __jwt(3600) };
var __nav = null, __toasts = [], __modals = [], __confirmAnswer = true, __logouts = [];
var window = { location: { replace: function(u) { __nav = u; } }, confirm: function(m) { __modals.push({ native: m }); return __confirmAnswer; }, _cmpSupabase: null };
var console = globalThis.console;
function t(k) { return '[' + k + ']'; }
function showToast(m) { __toasts.push(m); }
function _syncFailToast(m) { __toasts.push(m); }
function _syncRejectedLabel(r) { return (r || []).map(function(x) { return x.entity; }).join(', '); }
function _confirmDestroyModal(o) { __modals.push(o); }
var __unsaved = { entities: [], refused: [], settings: false, inFlight: false, any: false };
function _unsavedSummary() { return __unsaved; }
var __persisted = 0;
function _persistUnsent() { __persisted++; }
function _isApiErrMarker(r) { return !!(r && (r.__planRequired || r.__forbidden || r.__rateLimit)); }
// A scripted server: __responses is a queue of statuses; every call is recorded.
var __calls = [], __responses = [];
async function fetch(url, o) {
  __calls.push({ url: url, auth: o.headers.Authorization });
  var st = __responses.length ? __responses.shift() : 200;
  return { ok: st >= 200 && st < 300, status: st, headers: { get: function() { return null; } }, json: async function() { return { ok: true }; } };
}
var __timers = [];
var __realSetTimeout = require('timers').setTimeout;   // the declaration below replaces the global one
function setTimeout(fn, ms) { if (ms >= 500) { __timers.push(fn); return 0; } return __realSetTimeout(fn, ms); }
function __flush() { var q = __timers; __timers = []; q.forEach(function(f) { f(); }); }
function __sb(over) {
  var calls = { get: 0, refresh: 0, signOut: [] };
  window._cmpSupabase = { __calls: calls, auth: Object.assign({
    getSession: async function() { calls.get++; return { data: { session: null }, error: null }; },
    refreshSession: async function() { calls.refresh++; return { data: { session: null }, error: { name: 'AuthRetryableFetchError', status: 0 } }; },
    signOut: function(o) { calls.signOut.push(o || null); return Promise.resolve({}); }
  }, over || {}) };
  return calls;
}
function __session(uid, tok) { return { access_token: tok, user: { id: uid, email: uid === 'uid-1' ? 'qa@example.com' : 'other@example.com' } }; }
"""


@pytest.fixture(scope="module")
def page_text():
    return DASHBOARD.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def run(page_text):
    node = shutil.which("node")
    if not node:
        if os.environ.get("CI"):
            pytest.fail("node is required on CI: these are the only tests of the login-refresh rules")
        pytest.skip("node not installed")
    lines = page_text.split("\n")
    source = ("\n".join(_extract(lines, n, "var") for n in VARS) + "\n"
              + "\n".join(_fn(lines, n) for n in FUNCTIONS) + "\n")

    def _run(body, store=None):
        script = (PRELUDE.replace("__SEED__", json.dumps(store or {})) + source
                  + "\n(async function(){\n" + body + "\n})().then(function(r) { console.log(JSON.stringify(r)); process.exit(0); },"
                  + " function(e) { console.error(e && e.stack || e); process.exit(3); });\n")
        p = subprocess.run([node, "-"], input=script, capture_output=True, text=True, timeout=60)
        assert p.returncode == 0, p.stderr[-2000:]
        return json.loads(p.stdout.strip().splitlines()[-1])
    return _run


def _fn(lines, name):
    """A top-level function, plain or async, from its column-0 header to its column-0 brace."""
    for i, line in enumerate(lines):
        if line.startswith(f"function {name}(") or line.startswith(f"async function {name}("):
            for j in range(i + 1, len(lines)):
                if lines[j] == "}":
                    return "\n".join(lines[i:j + 1])
    raise AssertionError(f"function {name} not found at column 0 in dashboard.html")


def _fn_body(text, header):
    start = text.find(header)
    assert start >= 0, header + " not found"
    return text[start:text.find("\n}\n", start)]


# ── Source guards ────────────────────────────────────────────────────────────

def test_a_401_never_logs_out_directly(page_text):
    body = _fn_body(page_text, "async function apiCall(")
    assert "doLogout(" not in body
    assert "_refreshAuthOnce(" in body and "_sessionEnded()" in body


def test_no_logout_button_calls_dologout_without_the_unsaved_check(page_text):
    assert "onclick = doLogout;" not in page_text
    assert page_text.count("_confirmIfUnsaved('logout'") >= 5
    assert "_confirmIfUnsaved('reset'" in page_text


def test_sign_out_of_all_devices_warns_before_it_revokes(page_text):
    i = page_text.find("if (!confirm(t('stg_sec_signout_all_confirm'))) return;")
    block = page_text[i:i + 700]
    assert block.find("_confirmIfUnsaved(") < block.find("/api/auth/revoke-sessions")


def test_the_new_copy_exists_in_both_languages(page_text):
    for key in ["session_ended_kept_toast", "session_check_later_toast", "unsaved_warn_title", "unsaved_warn_logout",
                "unsaved_warn_reset", "unsaved_warn_areas", "unsaved_warn_stay", "unsaved_warn_logout_anyway",
                "unsaved_warn_reset_anyway", "confirm_sure_title"]:
        assert page_text.count(key + ":") == 2, key
    login = LOGIN.read_text(encoding="utf-8")
    assert login.count("msg_session_kept:") == 2 and "reason') === 'expired'" in login


# ── Which token is sent ──────────────────────────────────────────────────────

def test_a_fresh_token_is_sent_without_asking_the_sdk(run):
    r = run("var c = __sb(); var tok = await _authToken(); return [tok === CURRENT_USER.access_token, c.get];")
    assert r == [True, 0]


def test_an_expired_token_is_replaced_from_the_sdk_before_the_request(run):
    r = run("""
      CURRENT_USER.access_token = __jwt(-10);
      var c = __sb({ getSession: async function() { c.get++; return { data: { session: __session('uid-1', 'NEW') }, error: null }; } });
      await apiCall('GET', '/api/x');
      return { sent: __calls[0].auth, stored: JSON.parse(sessionStorage.getItem('cmp_session')).access_token };
    """)
    assert r == {"sent": "Bearer NEW", "stored": "NEW"}


def test_another_accounts_token_is_never_adopted(run):
    r = run("""
      var old = CURRENT_USER.access_token = __jwt(-10);
      __sb({ getSession: async function() { return { data: { session: __session('uid-2', 'THEIRS') }, error: null }; } });
      var tok = await _authToken();
      return [tok === old, _adoptAuthSession(__session('uid-2', 'THEIRS')), CURRENT_USER.access_token === old];
    """)
    assert r == [True, False, True]


def test_without_the_sdk_the_stored_token_is_used(run):
    r = run("var old = CURRENT_USER.access_token = __jwt(-10); return (await _authToken()) === old;")
    assert r is True


# ── A 401 ────────────────────────────────────────────────────────────────────

def test_a_401_is_refreshed_and_the_request_retried_once(run):
    r = run("""
      var c = __sb({ refreshSession: async function() { c.refresh++; return { data: { session: __session('uid-1', 'NEW') }, error: null }; } });
      __responses = [401, 200];
      var out = await apiCall('POST', '/api/sync', { a: 1 });
      __flush();
      return { out: out, auths: __calls.map(function(x) { return x.auth === 'Bearer NEW'; }), refresh: c.refresh, nav: __nav, toasts: __toasts.length };
    """)
    assert r == {"out": {"ok": True}, "auths": [False, True], "refresh": 1, "nav": None, "toasts": 0}


def test_many_401s_at_once_share_one_refresh(run):
    r = run("""
      var c = __sb({ refreshSession: async function() { c.refresh++; await new Promise(function(r) { __realSetTimeout(r, 20); }); return { data: { session: __session('uid-1', 'NEW') }, error: null }; } });
      __responses = [401, 401, 401, 200, 200, 200];
      var outs = await Promise.all([apiCall('GET', '/a'), apiCall('GET', '/b'), apiCall('GET', '/c')]);
      return { ok: outs.every(function(o) { return o && o.ok; }), refresh: c.refresh };
    """)
    assert r == {"ok": True, "refresh": 1}


@pytest.mark.parametrize("failure", [
    "{ data: { session: null }, error: { name: 'AuthRetryableFetchError', status: 0 } }",
    "{ data: { session: null }, error: { name: 'AuthApiError', status: 503 } }",
    "{ data: { session: null }, error: { name: 'AuthApiError', status: 429 } }",
    "{ data: { session: null }, error: { name: 'SomethingNew' } }",
    "{ data: { session: null }, error: { name: 'AuthRefreshDiscardedError', status: 409 } }",   # lost to another tab
    "{ data: { session: null }, error: { name: 'AuthApiError', status: 422 } }",
    "{ __timeout: true }",
])
def test_a_refresh_that_cannot_run_right_now_never_logs_out(run, failure):
    r = run("""
      var c = __sb({ refreshSession: async function() { c.refresh++; return %s; } });
      __unsaved = { entities: ['clients'], refused: [], settings: false, inFlight: false, any: true };
      __responses = [401, 401];
      var a = await apiCall('POST', '/api/sync', {});
      var b = await apiCall('GET', '/api/x');
      __flush();
      return { a: a, b: b, nav: __nav, refresh: c.refresh, calls: __calls.length, toasts: __toasts, kept: Object.keys(localStorage.__m) };
    """ % failure, store={"u_qa_example_com__cmp_clients_v1": "[]"})
    assert r["a"] is None and r["b"] is None
    assert r["nav"] is None, "no logout"
    assert r["refresh"] == 1, "the second 401 waits instead of hammering the auth service"
    assert r["calls"] == 2, "no retry without a new token"
    assert r["toasts"] == ["[session_check_later_toast]"], "one toast, not one per request"
    assert r["kept"] == ["u_qa_example_com__cmp_clients_v1"]


def test_a_fresh_token_that_is_rejected_again_does_not_log_out_or_refresh_in_a_loop(run):
    r = run("""
      var c = __sb({ refreshSession: async function() { c.refresh++; return { data: { session: __session('uid-1', 'NEW' + c.refresh) }, error: null }; } });
      __responses = [401, 401, 401];
      var a = await apiCall('GET', '/api/x');     // 401 -> refresh ok -> retry 401
      var b = await apiCall('GET', '/api/y');     // 401 on the fresh token: no second refresh
      __flush();
      return { a: a, b: b, refresh: c.refresh, nav: __nav };
    """)
    assert r == {"a": None, "b": None, "refresh": 1, "nav": None}


def test_without_the_sdk_a_401_is_try_later_not_a_wipe(run):
    r = run("__responses = [401]; var a = await apiCall('GET', '/api/x'); __flush(); return [a, __nav];",
            store={"u_qa_example_com__x": "1"})
    assert r == [None, None]


# ── A session that really ended ──────────────────────────────────────────────

DEAD = "{ data: { session: null }, error: { name: 'AuthApiError', status: 400, message: 'Invalid Refresh Token' } }"
STORE = {"u_qa_example_com__cmp_clients_v1": "[1]", "u_qa_example_com__cmp_unsent_v1": "{}",
         "cmp_session": "{}", "sb-YOUR_SUPABASE_PROJECT_REF-auth-token": "{}", "bt_org_data": "{}",
         "u_other_example_com__cmp_clients_v1": "[2]", "unrelated": "x"}


def test_a_dead_session_with_unsaved_work_keeps_this_accounts_records(run):
    r = run("""
      var c = __sb({ refreshSession: async function() { return %s; } });
      __unsaved = { entities: ['clients'], refused: [], settings: false, inFlight: false, any: true };
      __responses = [401];
      var a = await apiCall('POST', '/api/sync', {});
      var before = __nav;
      __flush();
      return { a: a, before: before, nav: __nav, toasts: __toasts, keys: Object.keys(localStorage.__m).sort(),
               signOut: c.signOut, persisted: __persisted };
    """ % DEAD, store=STORE)
    assert r["a"] is None and r["before"] is None
    assert r["nav"] == "login.html?reason=expired"
    assert r["toasts"] == ["[session_ended_kept_toast]"]
    assert r["keys"] == ["u_qa_example_com__cmp_clients_v1", "u_qa_example_com__cmp_unsent_v1", "unrelated"], \
        "this account's records stay; the login keys, shared caches and other accounts' data go"
    assert r["signOut"] == [{"scope": "local"}]
    assert r["persisted"] == 1


def test_a_dead_session_with_nothing_unsaved_logs_out_and_wipes_as_before(run):
    r = run("""
      __sb({ refreshSession: async function() { return %s; } });
      __responses = [401, 401];
      await apiCall('GET', '/api/x'); await apiCall('GET', '/api/y');
      __flush();
      return { nav: __nav, toasts: __toasts, keys: Object.keys(localStorage.__m) };
    """ % DEAD, store=STORE)
    assert r == {"nav": "login.html", "toasts": ["[session_expired_toast]"], "keys": ["unrelated"]}


def test_another_account_in_the_session_slot_ends_this_tabs_session(run):
    r = run("""
      __sb({ refreshSession: async function() { return { data: { session: __session('uid-2', 'THEIRS') }, error: null }; } });
      __responses = [401];
      await apiCall('GET', '/api/x'); __flush();
      return { nav: __nav, sentTheirs: __calls.some(function(x) { return x.auth === 'Bearer THEIRS'; }) };
    """)
    assert r == {"nav": "login.html", "sentTheirs": False}


def test_a_click_event_passed_to_dologout_is_not_keepdata(run):
    r = run("doLogout({ type: 'click', keepData: undefined }); return { nav: __nav, keys: Object.keys(localStorage.__m) };", store=STORE)
    assert r == {"nav": "login.html", "keys": ["unrelated"]}


# ── The warning ──────────────────────────────────────────────────────────────

def test_nothing_unsaved_means_no_warning(run):
    r = run("var done = 0; _confirmIfUnsaved('logout', function() { done++; }); return [done, __modals.length];")
    assert r == [1, 0]


def test_unsaved_work_asks_first_and_names_the_areas(run):
    r = run("""
      __unsaved = { entities: ['clients'], refused: ['invoices'], settings: true, inFlight: false, any: true };
      var done = 0; _confirmIfUnsaved('logout', function() { done++; });
      var m = __modals[0]; var before = done; m.onConfirm();
      return { before: before, after: done, title: m.title, msg: m.message, confirm: m.confirmLabel, cancel: m.cancelLabel };
    """)
    assert r["before"] == 0 and r["after"] == 1
    assert r["title"] == "[unsaved_warn_title]" and r["cancel"] == "[unsaved_warn_stay]"
    assert r["confirm"] == "[unsaved_warn_logout_anyway]"
    assert r["msg"] == "[unsaved_warn_logout] [unsaved_warn_areas]" and True


def test_a_save_still_going_up_also_asks_and_reset_has_its_own_wording(run):
    r = run("""
      __unsaved = { entities: [], refused: [], settings: false, inFlight: true, any: false };
      var done = 0; _confirmIfUnsaved('reset', function() { done++; });
      return [done, __modals[0].confirmLabel, __modals[0].message];
    """)
    assert r == [0, "[unsaved_warn_reset_anyway]", "[unsaved_warn_reset]"]


def test_the_blocking_gates_use_a_browser_confirm_and_respect_stay(run):
    r = run("""
      __unsaved = { entities: ['jobs'], refused: [], settings: false, inFlight: false, any: true };
      var done = 0; __confirmAnswer = false; _confirmIfUnsaved('logout', function() { done++; }, { native: true });
      var stay = done; __confirmAnswer = true; _confirmIfUnsaved('logout', function() { done++; }, { native: true });
      return [stay, done, typeof __modals[0].native];
    """)
    assert r == [0, 1, "string"]


def test_if_unsaved_work_cannot_be_determined_the_records_are_kept(run):
    r = run("""
      __sb({ refreshSession: async function() { return %s; } });
      _unsavedSummary = function() { throw new Error('boom'); };
      __responses = [401]; await apiCall('GET', '/api/x'); __flush();
      return __nav;
    """ % DEAD)
    assert r == "login.html?reason=expired"
