"""

Before this run the icon was told "saved" by whoever called it. Every load (boot, the
60 s poll, foreground, a tap) set it green without checking anything, so it read
"Saved" offline, after a 401/429/500, and over a red "Save failed". Unsaved edits were
also forgotten on reload, and the server's copy then replaced them.

Now one function, _syncPillSettle, decides the icon from _unsavedSummary(), and the
unsaved record ids survive a reload together with the last copy the server confirmed.
The ids are re-sent automatically once the server answers. On a reopen, a record the
server deleted meanwhile is not re-created, and an invoice or quote whose payment or
acceptance status the server changed keeps the server's copy.


"""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from page_helpers import DASHBOARD as _REPO_DASHBOARD, _extract

DASHBOARD = Path(os.environ.get("CMP_DASHBOARD") or _REPO_DASHBOARD)
MAIN_PY = Path(__file__).resolve().parents[1] / "main.py"

VARS = ["_pendingSync", "_failedSyncSticky", "_syncSnapshot", "_dirtyIds",
        "_settingsUnsent", "_settingsUnsentSince", "_settingsServerSeen", "_settingsBase", "_settingsLostNotice", "_refusedIds", "_dirtyGen", "_serverKnown", "_carriedIds", "_carriedKnown", "_carriedBase",
        "_UNSENT_KEY", "_SERVER_OWNED_FIELDS", "_droppedAreas", "_droppedTimer", "_SYNC_AREA_KEY",
        "_syncTimer", "_syncLastAnswer", "_syncPillState", "_syncPillTip", "_RESEND_PART_CHARS", "_resendFails",
        "_tooLargeIds", "_obxMirror", "_invInFlight"]
FUNCTIONS = ["_markDirty", "_unsavedSummary", "_persistUnsent", "_restoreUnsent", "_isRetryableRejection",
             "_noteServerList", "_noteDropped", "_syncRejectedLabel", "_seedSyncSnapshot", "_protectedJobId",
             "_reconcileRemote", "_deltaSyncPayload", "_commitSyncSnapshot", "_tipKey", "_syncPillSettle",
             "_adoptServerRecord", "_ownedBase", "_ownedFieldsDiffer", "_unsentPayloadFor", "_resendUnsent", "_pruneGoneDirty",
             "_isPrivateSettingKey", "_settingsKeyJson", "_settingsChangedKeys", "_settingsKeysToKeep",
             "_releaseUncheckedHolds", "_syncShaperFor",
             # 2026-11-10: invoices and board lists are sent through shapes that leave file bytes out,
             # a too-large record is named on the icon, and a paid invoice keeps its waiting files.
             "_tooLargeLabels", "_obxGraftWaiting", "_obxRefDone", "_obxSendRef", "_obxSendRefs", "_obxLsReplacer",
             "_obxSaveColl", "_invoiceSyncShape", "_groupSyncShape",
             # 2026-11-15: what a save names as the payment it knew, and the reopen case
             "_payName", "_payBaseFor", "_invUnseenPayment"]

# What the extracted code expects around it. _setSyncState is replaced by a recorder:
# the DOM is not what is under test, the DECISION is.
PRELUDE = """
var USER_NS = 'u_qa__';
var SENSITIVE_SETTINGS_KEYS = ['resendApiKey', 'ownerEmail'];
var __store = __SEED__;
var localStorage = {
  getItem: function(k) { return Object.prototype.hasOwnProperty.call(__store, k) ? __store[k] : null; },
  setItem: function(k, v) { __store[k] = String(v); },
  removeItem: function(k) { delete __store[k]; }
};
var __timers = [];
function setTimeout(fn, ms) { __timers.push(fn); return __timers.length; }
function clearTimeout(id) {}
function __flushTimers() { var t = __timers; __timers = []; t.forEach(function(f) { f(); }); }
function t(k) { return '[' + k + ']'; }
var __pill = [], __toasts = [];
function _setSyncState(state, tip) { _syncPillState = state || null; __pill.push({ state: state || null, tip: typeof tip === 'function' ? tip() : (tip || null) }); }
function _syncFailToast(m) { __toasts.push(m); }
var _bgSyncPending = null, _logoutInFlight = false;
var jobSubView = 'list', jobActiveId = null, invSubView = 'list', _invEditorDirty = false, quoteSubView = 'list';
var LS_INV_KEY = 'inv', LS_QUOTES_KEY = 'qt';
var CLIENTS = [], INVOICES = [], QUOTES = [], GROUPS = [], SETTINGS = { company: 'QA' };
// The re-send hands each piece to bgSync. The recorder answers like the server:
// __syncAccepts true commits it (a 200), false leaves it unsent.
var __sent = [], __syncAccepts = true;
function bgSync(payload, opts) {
  __sent.push({ payload: JSON.parse(JSON.stringify(payload)), auto: !!(opts && opts.auto) });
  if (__syncAccepts) {
    var delta = _deltaSyncPayload(payload);
    if (delta) _commitSyncSnapshot(delta, []);
    if (payload.settings) _settingsUnsent = false;
  }
  return Promise.resolve();
}
"""


@pytest.fixture(scope="module")
def page_text():
    return DASHBOARD.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def run(page_text):
    node = shutil.which("node")
    if not node:
        if os.environ.get("CI"):
            pytest.fail("node is required on CI: these are the only tests of the save icon's truth")
        pytest.skip("node not installed")
    lines = page_text.split("\n")
    init = next((l for l in lines if l.startswith("Object.keys(_dirtyIds).forEach(function(e) { _refusedIds[e]")), None)
    assert init, "the per-entity state initialiser is missing"
    source = ("\n".join(_extract(lines, n, "var") for n in VARS) + "\n" + init + "\n"
              + "\n".join(_extract(lines, n, "function") for n in FUNCTIONS) + "\n"
              + "function __last() { return __pill[__pill.length - 1]; }\n")

    def _run(body, store=None):
        script = (PRELUDE.replace("__SEED__", json.dumps(store or {})) + source
                  + "\n(async function(){\n" + body + "\n})().then(function(r) { console.log(JSON.stringify(r)); },"
                  + " function(e) { console.error(e && e.stack || e); process.exit(3); });\n")
        p = subprocess.run([node, "-"], input=script, capture_output=True, text=True, timeout=60)
        assert p.returncode == 0, p.stderr[-2000:]
        return json.loads(p.stdout.strip().splitlines()[-1])
    return _run


def _fn_body(text, header):
    start = text.find(header)
    assert start >= 0, header + " not found"
    return text[start:text.find("\n}\n", start)]


# ── Source guards: a green "Saved" has exactly one author ────────────────────

def test_only_the_painter_ever_sets_saved(page_text):
    assert page_text.count("_setSyncState('synced'") == 1
    assert "_setSyncState('synced'" in _fn_body(page_text, "function _syncPillSettle(")


def test_a_load_never_writes_the_icon_directly(page_text):
    body = _fn_body(page_text, "async function loadFromBackend() {")
    assert "_setSyncState(" not in body
    assert "_syncPillSettle(" in body and "_resendUnsent(" in body


def test_the_tap_handler_does_not_declare_saved(page_text):
    start = page_text.find("syncBtn.onclick = function() {")
    assert start >= 0
    handler = page_text[start:page_text.find("\n      };\n", start)]
    assert "_setSyncState('synced'" not in handler
    assert "_syncPillSettle(" in handler


def test_the_button_does_not_claim_synced_before_anything_is_checked(page_text):
    assert 'data-i18n-title="ttl_synced"' not in page_text


def test_the_welcome_tour_check_does_not_save_settings_on_every_load(page_text):
    body = _fn_body(page_text, "function _maybeShowWelcomeTour() {")
    branch = body[body.find("if (_hasAnyRealData()) {"):]
    branch = branch[:branch.find("return;")]
    assert not re.search(r"^\s*_saveOnboarding\(\);", branch, re.M), "an unconditional settings save after every load"


def test_every_new_icon_string_exists_in_both_languages(page_text):
    for key in ["sync_tip_unsent", "sync_tip_offline", "sync_tip_refused", "sync_tip_checking",
                "sync_toast_unreachable", "sync_toast_carried_dropped"]:
        assert page_text.count(key + ":") == 2, key


def test_the_server_still_marks_its_temporary_failures():
    """The client re-sends what the server says it will retry. If that wording
    changes, temporary failures would be shown as refusals and never re-sent."""
    assert MAIN_PY.read_text(encoding="utf-8").count("retry automatically") >= 3


# ── What counts as unsaved ───────────────────────────────────────────────────

def test_nothing_unsaved_at_rest(run):
    r = run("return _unsavedSummary();")
    assert r["any"] is False and r["inFlight"] is False


def test_a_dirty_record_a_failure_flag_and_unsent_settings_all_count(run):
    r = run("""
      _markDirty('clients', 'c1');
      var a = _unsavedSummary();
      _dirtyIds.clients.clear(); _failedSyncSticky.jobs = true;
      var b = _unsavedSummary();
      _failedSyncSticky.jobs = false; _settingsUnsent = true;
      var c = _unsavedSummary();
      return [a, b, c];
    """)
    assert r[0]["entities"] == ["clients"] and r[0]["any"]
    assert r[1]["entities"] == ["jobs"] and r[1]["any"]
    assert r[2]["settings"] is True and r[2]["any"]


def test_a_save_going_up_or_queued_is_in_flight(run):
    r = run("""
      _pendingSync.quotes = 1; var a = _unsavedSummary().inFlight; _pendingSync.quotes = 0;
      _bgSyncPending = { clients: [] }; var b = _unsavedSummary().inFlight; _bgSyncPending = null;
      return [a, b, _unsavedSummary().inFlight];
    """)
    assert r == [True, True, False]


# ── The race: an edit made while its record's POST is in flight ─────────────

def test_an_edit_made_during_a_post_stays_unsaved_after_that_post_lands(run):
    r = run("""
      var rec = { id: 'c1', name: 'A' };
      var sent = _deltaSyncPayload({ clients: [rec] });       // POST 1 goes out with name A
      _markDirty('clients', 'c1');                             // user edits again while it is in flight
      _commitSyncSnapshot(sent, []);                           // POST 1 lands
      return { stillDirty: _dirtyIds.clients.has('c1'), gensNotPosted: JSON.stringify(sent).indexOf('_gens') < 0 };
    """)
    assert r == {"stillDirty": True, "gensNotPosted": True}


def test_a_post_with_no_newer_edit_clears_its_records(run):
    r = run("""
      var sent = _deltaSyncPayload({ clients: [{ id: 'c1', name: 'A' }] });
      _commitSyncSnapshot(sent, []);
      return { dirty: _dirtyIds.clients.has('c1'), any: _unsavedSummary().any };
    """)
    assert r == {"dirty": False, "any": False}


def test_an_edit_undone_before_it_went_out_is_clean_but_not_while_a_post_is_in_flight(run):
    r = run("""
      var rec = { id: 'c1', name: 'A' };
      _commitSyncSnapshot(_deltaSyncPayload({ clients: [rec] }), []);   // server has A
      _markDirty('clients', 'c1');                                      // typed, then undone
      _pendingSync.clients = 1; _deltaSyncPayload({ clients: [rec] }); var whileInFlight = _dirtyIds.clients.has('c1');
      _pendingSync.clients = 0; _deltaSyncPayload({ clients: [rec] }); var after = _dirtyIds.clients.has('c1');
      return [whileInFlight, after];
    """)
    assert r == [True, False]


# ── Refused vs temporarily failed ────────────────────────────────────────────


def test_a_refused_record_stays_unsaved_but_is_not_kept_through_a_reload(run):
    r = run("""
      var sent = _deltaSyncPayload({ clients: [{ id: 'c1', name: 'A' }, { id: 'c2', name: 'B' }] });
      _commitSyncSnapshot(sent, [{ entity: 'clients', id: 'c2', reason: 'Record belongs to another user' }]);
      var u = _unsavedSummary();
      return { refused: u.refused, entities: u.entities, dirty: Array.from(_dirtyIds.clients),
               stored: localStorage.getItem(_UNSENT_KEY) };
    """)
    assert r["refused"] == ["clients"] and r["entities"] == []
    assert r["dirty"] == ["c2"]
    assert r["stored"] is None, "a refused record must not be restored on reopen"


def test_a_whole_area_permission_refusal_marks_every_sent_record_refused(run):
    r = run("""
      var sent = _deltaSyncPayload({ invoices: [{ id: 'i1' }, { id: 'i2' }] });
      _commitSyncSnapshot(sent, [{ entity: 'invoices', domain: 'invoices', reason: "You don't have permission to edit invoices" }]);
      return Array.from(_refusedIds.invoices).sort();
    """)
    assert r == ["i1", "i2"]


def test_a_temporary_server_failure_stays_unsent_and_is_not_called_a_refusal(run):
    r = run("""
      var sent = _deltaSyncPayload({ clients: [{ id: 'c1', name: 'A' }] });
      _commitSyncSnapshot(sent, [{ entity: 'clients', reason: 'Ownership verification unavailable — this entity was not synced. It will retry automatically.' }]);
      var u = _unsavedSummary();
      return { entities: u.entities, refused: u.refused, kept: JSON.parse(localStorage.getItem(_UNSENT_KEY)).ids.clients };
    """)
    assert r == {"entities": ["clients"], "refused": [], "kept": ["c1"]}


# ── Kept through a reload ────────────────────────────────────────────────────

def test_unsaved_ids_what_the_server_had_and_settings_survive_a_reload(run):
    stored = run("""
      _commitSyncSnapshot(_deltaSyncPayload({ invoices: [{ id: 'INV-1', status: 'sent', notes: '' }] }), []);   // the server has it
      _deltaSyncPayload({ invoices: [{ id: 'INV-1', status: 'sent', notes: 'v2' }, { id: 'INV-2', status: 'draft' }] });   // edits that fail
      _settingsUnsent = true; _settingsUnsentSince = Date.now(); _persistUnsent();
      return localStorage.getItem(_UNSENT_KEY);
    """)
    state = json.loads(stored)
    assert state["ids"] == {"invoices": ["INV-1", "INV-2"]} and state["settings"] is True
    assert state["known"] == {"invoices": ["INV-1"]}, "only the record the server had"
    assert state["owned"]["invoices"]["INV-1"] == {"status": "sent"}, "the server-owned fields, nothing else"
    assert "notes" not in stored and "v2" not in stored, "no record content is stored"
    r = run("""
      _restoreUnsent();
      return { dirty: Array.from(_dirtyIds.invoices), carried: Array.from(_carriedIds.invoices),
               held: Array.from(_carriedKnown.invoices), base: _carriedBase.invoices['INV-1'] || null,
               settings: _settingsUnsent, notice: _settingsLostNotice, any: _unsavedSummary().any };
    """, store={"u_qa__cmp_unsent_v1": stored})
    assert r["dirty"] == ["INV-1", "INV-2"] and r["carried"] == ["INV-1", "INV-2"]
    assert r["held"] == ["INV-1"] and r["base"] == {"status": "sent"}
    assert r["settings"] is False and r["notice"] is True, "a settings change is not carried; the user is told"
    assert r["any"] is True


def test_a_carried_record_the_server_had_is_held_until_the_servers_list_is_checked(run):
    stored = json.dumps({"v": 1, "ids": {"clients": ["c1", "c2"]}, "known": {"clients": ["c1"]}})
    r = run("""
      _restoreUnsent();
      var before = _deltaSyncPayload({ clients: [{ id: 'c1', name: 'A2' }, { id: 'c2', name: 'New' }] });
      _reconcileRemote('clients', [{ id: 'c1', name: 'A2' }, { id: 'c2', name: 'New' }], [{ id: 'c1', name: 'A' }]);
      var after = _deltaSyncPayload({ clients: [{ id: 'c1', name: 'A2' }, { id: 'c2', name: 'New' }] });
      return { before: before.clients.map(function(c) { return c.id; }), after: after.clients.map(function(c) { return c.id; }) };
    """, store={"u_qa__cmp_unsent_v1": stored})
    assert r["before"] == ["c2"], "c1 was on the server: not sent until checked; c2 is new: sent at once"
    assert r["after"] == ["c1", "c2"], "checked and still there: released, and the local edit wins"


def test_a_settings_change_left_unsaved_is_not_carried_into_the_next_visit(run):
    stored = json.dumps({"v": 1, "ids": {}, "settings": True})
    r = run("_restoreUnsent(); return [_settingsUnsent, _settingsLostNotice, _unsavedSummary().any];", store={"u_qa__cmp_unsent_v1": stored})
    assert r == [False, True, False]


def test_the_key_is_dropped_once_everything_is_saved(run):
    r = run("""
      var sent = _deltaSyncPayload({ jobs: [{ id: 'JOB-1' }] });
      var during = localStorage.getItem(_UNSENT_KEY) !== null;
      _commitSyncSnapshot(sent, []);
      return [during, localStorage.getItem(_UNSENT_KEY)];
    """)
    assert r == [True, None]


@pytest.mark.parametrize("raw", ["not json", '{"v":2,"ids":{"jobs":["x"]}}',
                                 '{"v":1,"ids":{"__proto__":["x"],"nope":["y"],"jobs":[1,null,""]}}'])
def test_a_damaged_or_foreign_key_restores_nothing(run, raw):
    r = run("_restoreUnsent(); return _unsavedSummary();", store={"u_qa__cmp_unsent_v1": raw})
    assert r["any"] is False


def test_a_task_deleted_before_a_reload_is_still_deleted_after_it(run):
    stored = run("""
      _commitSyncSnapshot(_deltaSyncPayload({ groups: [{ id: 'g1', tasks: [{ id: 't1' }, { id: 't2' }] }] }), []);
      _deltaSyncPayload({ groups: [{ id: 'g1', tasks: [{ id: 't1' }] }] });          // t2 deleted, the save fails
      return localStorage.getItem(_UNSENT_KEY);
    """)
    r = run("""
      _restoreUnsent();
      _reconcileRemote('groups', [{ id: 'g1', tasks: [{ id: 't1' }] }], [{ id: 'g1', tasks: [{ id: 't1' }, { id: 't2' }, { id: 't9' }] }]);
      var out = _deltaSyncPayload({ groups: [{ id: 'g1', tasks: [{ id: 't1' }] }] });
      return out.groups[0]._del;
    """, store={"u_qa__cmp_unsent_v1": stored})
    assert r == ["t2"]


# ── A reopen settles carried work against the server ─────────────────────────

def test_a_carried_record_the_server_deleted_meanwhile_is_not_recreated(run):
    stored = json.dumps({"v": 1, "ids": {"clients": ["c1", "c2"]}, "known": {"clients": ["c1"]}})
    r = run("""
      _restoreUnsent();
      var merged = _reconcileRemote('clients', [{ id: 'c1', name: 'A2' }, { id: 'c2', name: 'New' }], [{ id: 'c3', name: 'Other' }]);
      __flushTimers();
      return { merged: merged.map(function(c) { return c.id; }).sort(), dirty: Array.from(_dirtyIds.clients), toasts: __toasts };
    """, store={"u_qa__cmp_unsent_v1": stored})
    assert r["merged"] == ["c2", "c3"], "c1 was on the server before and is gone now; c2 is new and is kept"
    assert r["dirty"] == ["c2"]
    assert r["toasts"] == ["[sync_toast_carried_dropped]"]


def test_an_offline_invoice_edit_never_undoes_a_payment_made_meanwhile(run):
    stored = json.dumps({"v": 1, "ids": {"invoices": ["i1", "i2"]}, "known": {"invoices": ["i1", "i2"]},
                         "owned": {"invoices": {"i1": {"status": "sent"}, "i2": {"status": "sent"}}}})
    r = run("""
      _restoreUnsent();
      INVOICES = [{ id: 'i1', status: 'sent', notes: 'offline note' }, { id: 'i2', status: 'sent', notes: 'offline note' }];
      var server = [{ id: 'i1', status: 'paid', paidAt: '2026-11-08T10:00:00', notes: '' }, { id: 'i2', status: 'sent', notes: '' }];
      var early = _deltaSyncPayload({ invoices: INVOICES });                  // a save before the server list arrived
      INVOICES = _reconcileRemote('invoices', INVOICES, server);               // the merge
      await _resendUnsent({ invoices: server });
      __flushTimers();
      return { early: early, sent: __sent.map(function(s) { return (s.payload.invoices || []).map(function(i) { return i.id; }); }),
               i1: INVOICES.filter(function(i) { return i.id === 'i1'; })[0], toasts: __toasts, dirty: Array.from(_dirtyIds.invoices) };
    """, store={"u_qa__cmp_unsent_v1": stored})
    assert r["early"] is None, "nothing carried goes out before the server's copy has been checked"
    assert r["sent"] == [["i2"]], "the paid invoice is never re-sent; the unchanged one is"
    assert r["i1"]["status"] == "paid" and r["i1"]["paidAt"], "the server's paid copy replaces the stale local one at the merge"
    assert r["toasts"] == ["[sync_toast_carried_dropped]"]
    assert r["dirty"] == []


def test_invoices_and_quotes_are_never_resent_without_the_servers_current_list(run):
    r = run("""
      INVOICES = [{ id: 'i1', status: 'sent' }]; _markDirty('invoices', 'i1');
      await _resendUnsent({ invoices: null });
      return { sent: __sent.length, dirty: _dirtyIds.invoices.has('i1') };
    """)
    assert r == {"sent": 0, "dirty": True}


# ── The painter's decision ───────────────────────────────────────────────────

def test_the_painter(run):
    r = run("""
      var out = {};
      CLIENTS = [{ id: 'c1' }];
      _syncPillSettle({ saved: true }); out.savedNothingElse = __last().state;
      _markDirty('clients', 'c1');
      _syncPillSettle({ saved: true }); out.savedButOtherUnsent = __last().state;
      _syncPillSettle({ answered: false }); out.unsentOffline = __last();
      _syncPillSettle({ answered: true }); out.unsentOnline = __last();
      _pendingSync.clients = 1; _syncPillSettle({ saved: true }); out.inFlight = __last().state; _pendingSync.clients = 0;
      _dirtyIds.clients.clear();
      _syncLastAnswer = false; _syncPillSettle({ answered: false }); out.offlineNothing = __last();
      _syncLastAnswer = true; _syncPillSettle({ answered: true }); out.pollOnline = __last();
      _syncPillSettle({ asked: true, answered: true }); out.tapOnline = __last().state;
      _syncPillSettle({ asked: true, answered: false }); out.tapOffline = __last().state;
      _syncLastAnswer = null; _syncTimer = null; _syncPillState = null; _syncPillSettle({}); out.bootUnknown = __last();
      return out;
    """)
    assert r["savedNothingElse"] == "synced"
    assert r["savedButOtherUnsent"] == "failed", "another record's unsent edit must keep the icon red"
    assert r["unsentOffline"] == {"state": "failed", "tip": "[sync_offline_local]"}
    assert r["unsentOnline"] == {"state": "failed", "tip": "[sync_tip_unsent]"}
    assert r["inFlight"] == "syncing"
    assert r["offlineNothing"] == {"state": None, "tip": "[sync_tip_offline]"}
    assert r["pollOnline"] == {"state": None, "tip": "[sync_tip_idle]"}, "a background check never flashes Saved"
    assert r["tapOnline"] == "synced"
    assert r["tapOffline"] is None
    assert r["bootUnknown"] == {"state": None, "tip": "[sync_tip_checking]"}


def test_a_background_check_does_not_cut_a_saved_short(run):
    r = run("""
      _syncPillSettle({ saved: true });
      var n = __pill.length;
      _syncPillSettle({ answered: true });
      return { state: __last().state, repainted: __pill.length !== n };
    """)
    assert r == {"state": "synced", "repainted": False}


# ── The automatic re-send ────────────────────────────────────────────────────

def test_the_resend_sends_only_unsaved_records_that_still_exist_and_were_not_refused(run):
    r = run("""
      CLIENTS = [{ id: 'c1', name: 'A' }, { id: 'c2', name: 'B' }, { id: 'c3', name: 'C' }];
      _markDirty('clients', 'c1'); _markDirty('clients', 'c2'); _refusedIds.clients.add('c2');
      _markDirty('clients', 'gone');                       // deleted on this device since
      _settingsUnsent = true; _settingsServerSeen = true;
      await _resendUnsent({});
      return { parts: __sent.map(function(s) { return Object.keys(s.payload); }),
               sent: __sent[0].payload.clients.map(function(c) { return c.id; }), auto: __sent[0].auto,
               pruned: !_dirtyIds.clients.has('gone'), refusedStillDirty: _dirtyIds.clients.has('c2'), icon: __last().state };
    """)
    assert r["parts"] == [["clients"], ["settings"]], "each area and the settings go on their own"
    assert r["sent"] == ["c1"] and r["auto"] is True and r["pruned"] and r["refusedStillDirty"]
    assert r["icon"] == "failed", "the refused record still keeps the icon red"


def test_a_large_resend_goes_in_pieces_under_the_size_cap(run):
    r = run("""
      var big = new Array(200001).join('x');
      CLIENTS = [{ id: 'c1', note: big }, { id: 'c2', note: big }, { id: 'c3', note: 'small' }];
      ['c1', 'c2', 'c3'].forEach(function(id) { _markDirty('clients', id); });
      await _resendUnsent({});
      return __sent.map(function(s) { return s.payload.clients.map(function(c) { return c.id; }); });
    """)
    assert r == [["c1"], ["c2", "c3"]]


def test_a_failed_resend_backs_off_and_a_tap_overrides_it(run):
    r = run("""
      CLIENTS = [{ id: 'c1', name: 'A' }];
      _markDirty('clients', 'c1');
      __syncAccepts = false;
      await _resendUnsent({});                             // fails: back off
      var waitMin = Math.round((_resendNextAt - Date.now()) / 60000);
      await _resendUnsent({});                             // inside the wait: nothing sent
      var duringWait = __sent.length;
      _resendAsked = true; await _resendUnsent({});        // a tap: sent now, and it is not quiet
      var tap = __sent[__sent.length - 1];
      __syncAccepts = true; _resendAsked = true; await _resendUnsent({});   // succeeds: back-off cleared
      return { waitMin: waitMin, duringWait: duringWait, tapAuto: tap.auto, fails: _resendFails, nextAt: _resendNextAt,
               dirty: _dirtyIds.clients.has('c1'), icon: __last().state };
    """)
    assert r["waitMin"] == 1 and r["duringWait"] == 1
    assert r["tapAuto"] is False
    assert r["fails"] == 0 and r["nextAt"] == 0 and r["dirty"] is False
    assert r["icon"] == "synced"


def test_nothing_unsent_means_nothing_is_sent(run):
    r = run("CLIENTS = [{ id: 'c1' }]; await _resendUnsent({}); return __sent.length;")
    assert r == 0


def test_an_undo_made_while_its_save_is_going_up_is_sent_again(run):
    r = run("""
      _commitSyncSnapshot(_deltaSyncPayload({ clients: [{ id: 'c1', name: 'A' }] }), []);   // server has A
      var first = _deltaSyncPayload({ clients: [{ id: 'c1', name: 'B' }] });                 // B goes out
      _pendingSync.clients = 1;
      var undo = _deltaSyncPayload({ clients: [{ id: 'c1', name: 'A' }] });                  // back to A mid-flight
      _commitSyncSnapshot(first, []); _pendingSync.clients = 0;                              // B lands
      return { undoSent: !!(undo && undo.clients && undo.clients[0].name === 'A'), stillDirty: _dirtyIds.clients.has('c1') };
    """)
    assert r == {"undoSent": True, "stillDirty": True}


def test_logout_never_writes_the_list_back(run):
    r = run("""
      _markDirty('clients', 'c1'); _persistUnsent();
      localStorage.removeItem(_UNSENT_KEY); _logoutInFlight = true;      // _clearAppStorage, then the unload flush
      _deltaSyncPayload({ clients: [{ id: 'c2', name: 'X' }] }); _persistUnsent();
      return localStorage.getItem(_UNSENT_KEY);
    """)
    assert r is None


def test_settings_are_not_resent_before_the_servers_copy_arrived(run):
    r = run("""
      _settingsUnsent = true;
      await _resendUnsent({}); var before = __sent.length;
      _settingsServerSeen = true; await _resendUnsent({});
      return [before, __sent.length];
    """)
    assert r == [0, 1], "a device copy of the settings has no private keys; sending it first would blank them"


def test_a_record_still_in_the_typing_delay_is_not_sent_twice(run):
    r = run("""
      CLIENTS = [{ id: 'c1', name: 'A' }]; _markDirty('clients', 'c1');
      _bgSyncPending = { clients: CLIENTS };
      await _resendUnsent({});
      return __sent.length;
    """)
    assert r == 0


def test_a_record_deleted_on_this_device_stops_counting_as_unsaved(run):
    r = run("""
      CLIENTS = [{ id: 'c1' }]; _markDirty('clients', 'c1'); _markDirty('clients', 'gone');
      _syncPillSettle({}); var a = __last().state;
      CLIENTS = [];  _syncPillSettle({}); var b = __last().state;
      return [a, b, Array.from(_dirtyIds.clients)];
    """)
    assert r == ["failed", None, []]


def test_when_storage_is_full_the_list_is_dropped_not_left_stale(run):
    r = run("""
      localStorage.setItem(_UNSENT_KEY, '{"v":1,"ids":{"clients":["old"]}}');
      localStorage.setItem = function() { throw new Error('QuotaExceededError'); };
      _markDirty('clients', 'c1'); _persistUnsent();
      return localStorage.getItem(_UNSENT_KEY);
    """)
    assert r is None, "an older list left behind would resurrect records already saved"


def test_settings_merge_keeps_only_the_keys_this_device_changed(run):
    r = run("""
      SETTINGS = { companyName: 'Acme', dateFormat: 'MDY', taxRate: 8.25, ownerEmail: 'o@x.co' };
      _settingsBase = _settingsKeyJson(SETTINGS);
      SETTINGS.dateFormat = 'DMY';                              // the unsaved change
      var inVisit = _settingsKeysToKeep();
      _settingsBase = null;                                     // no baseline at all
      var unknown = _settingsKeysToKeep();
      return { inVisit: inVisit, unknown: unknown.sort() };
    """)
    assert r["inVisit"] == ["dateFormat"]
    assert r["unknown"] == ["companyName", "dateFormat", "taxRate"], "never a private key"


def test_a_released_record_takes_the_servers_copy_as_its_base(run):
    stored = json.dumps({"v": 1, "ids": {"invoices": ["i1"]}, "known": {"invoices": ["i1"]}, "owned": {"invoices": {"i1": {"status": "sent"}}}})
    r = run("""
      _restoreUnsent();
      _reconcileRemote('invoices', [{ id: 'i1', status: 'paid', paidAt: 'x', notes: 'paid by hand offline' }], [{ id: 'i1', status: 'sent', notes: '' }]);
      return { dirty: _dirtyIds.invoices.has('i1'), base: _ownedBase('invoices', 'i1') };
    """, store={"u_qa__cmp_unsent_v1": stored})
    assert r["dirty"] is True, "the server didn't change it: the user's own payment record goes out"
    assert r["base"] == {"status": "sent"}, "and the next reopen compares against the server's copy, not the stale carry"


def test_an_empty_server_list_never_counts_as_deletion_when_asked(run):
    stored = json.dumps({"v": 1, "ids": {"groups": ["g1"]}, "known": {"groups": ["g1"]}})
    r = run("""
      _restoreUnsent();
      var dropped = _noteServerList('groups', [], [{ id: 'g1', tasks: [] }], { noDeletes: true });
      return { dropped: dropped, dirty: _dirtyIds.groups.has('g1'), held: _carriedKnown.groups.size };
    """, store={"u_qa__cmp_unsent_v1": stored})
    assert r == {"dropped": [], "dirty": True, "held": 0}


def test_two_resends_never_overlap(run):
    r = run("""
      CLIENTS = [{ id: 'c1', name: 'A' }]; _markDirty('clients', 'c1');
      _resendRunning = true; await _resendUnsent({});
      return __sent.length;
    """)
    assert r == 0


def test_a_carried_invoice_with_no_recorded_base_still_never_undoes_a_payment(run):
    stored = json.dumps({"v": 1, "ids": {"invoices": ["i1"]}, "known": {"invoices": ["i1"]}})   # no owned base kept
    r = run("""
      _restoreUnsent();
      var local = [{ id: 'i1', status: 'sent', notes: 'offline note' }];
      var merged = _reconcileRemote('invoices', local, [{ id: 'i1', status: 'paid', paidAt: '2026-11-08T10:00:00' }]);
      return { status: merged[0].status, dirty: _dirtyIds.invoices.has('i1') };
    """, store={"u_qa__cmp_unsent_v1": stored})
    assert r == {"status": "paid", "dirty": False}


def test_an_unsent_list_left_by_another_account_is_never_restored(run):
    """."""
    stored = run("""
      globalThis.CURRENT_USER = { user_id: 'account-A' };
      _markDirty('clients', 'c1'); _persistUnsent();
      return localStorage.getItem(_UNSENT_KEY);
    """)
    assert json.loads(stored)["uid"] == "account-A"
    other = run("globalThis.CURRENT_USER = { user_id: 'account-B' }; _restoreUnsent(); return [_unsavedSummary().any, localStorage.getItem(_UNSENT_KEY)];",
                store={"u_qa__cmp_unsent_v1": stored})
    assert other == [False, None]
    same = run("globalThis.CURRENT_USER = { user_id: 'account-A' }; _restoreUnsent(); return _unsavedSummary().any;",
               store={"u_qa__cmp_unsent_v1": stored})
    assert same is True


def test_a_reopened_device_does_not_vouch_for_a_payment_it_never_saw(run):
    """
    A new invoice's first save lands and its answer is lost (the tab was killed), so
    the device does not know the server has it. It is paid from elsewhere. On
    reopening, the carried record used to get the server's PAID copy as its baseline
    while its own copy still said sent, so the automatic re-send named the server's
    own paid date and the server let it un-pay.
    """
    stored = json.dumps({"v": 1, "ids": {"invoices": ["i1"]}, "known": {}})        # not known to be on the server
    r = run("""
      _restoreUnsent();
      var local = [{ id: 'i1', status: 'sent', notes: 'made on the phone' }];
      var merged = _reconcileRemote('invoices', local, [{ id: 'i1', status: 'paid', paidAt: '2026-11-08T10:00:00' }]);
      return { kept: merged[0].notes, status: merged[0].status, dirty: _dirtyIds.invoices.has('i1'),
               baseline: _syncSnapshot.invoices.i1 === undefined, names: _payBaseFor('i1') };
    """, store={"u_qa__cmp_unsent_v1": stored})
    # The edit is still this device's unsent work, and it names no payment: the server keeps the payment and saves the rest.
    assert r == {"kept": "made on the phone", "status": "sent", "dirty": True, "baseline": True, "names": ""}


def test_a_carried_deliberate_unmark_still_names_the_payment_it_knew(run):
    """The device had synced the payment, the user un-marked it offline, the page was reopened."""
    stored = json.dumps({"v": 1, "ids": {"invoices": ["i1"]}, "known": {"invoices": ["i1"]},
                         "owned": {"invoices": {"i1": {"status": "paid", "paidAt": "2026-11-08T10:00:00"}}}})
    r = run("""
      _restoreUnsent();
      var local = [{ id: 'i1', status: 'sent' }];
      var merged = _reconcileRemote('invoices', local, [{ id: 'i1', status: 'paid', paidAt: '2026-11-08T10:00:00' }]);
      return { status: merged[0].status, dirty: _dirtyIds.invoices.has('i1'), names: _payBaseFor('i1') };
    """, store={"u_qa__cmp_unsent_v1": stored})
    assert r == {"status": "sent", "dirty": True, "names": "2026-11-08T10:00:00"}


def test_a_carried_edit_of_an_unpaid_invoice_is_released_as_before(run):
    stored = json.dumps({"v": 1, "ids": {"invoices": ["i1", "i2"]}, "known": {}})
    r = run("""
      _restoreUnsent();
      var local = [{ id: 'i1', status: 'sent', notes: 'x' }, { id: 'i2', status: 'paid', paidAt: 'mine' }];
      _reconcileRemote('invoices', local, [{ id: 'i1', status: 'sent' }, { id: 'i2', status: 'sent' }]);
      return { one: JSON.parse(_syncSnapshot.invoices.i1).status, two: JSON.parse(_syncSnapshot.invoices.i2).status,
               dirty: [_dirtyIds.invoices.has('i1'), _dirtyIds.invoices.has('i2')] };
    """, store={"u_qa__cmp_unsent_v1": stored})
    # A payment recorded offline on this device is still sent (the server's copy is the baseline it is compared with).
    assert r == {"one": "sent", "two": "sent", "dirty": [True, True]}
