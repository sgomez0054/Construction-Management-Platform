"""

The server settles every number (number_guard.py, test_number_guard.py,
test_routes_security.py::TestARecordNumberIsGivenOutOnce). The app still makes a
number up at once, so a new record never waits for the server; these tests pull
the REAL functions out of dashboard.html and run them in node (the idiom of
test_invoice_payment_base.py): how the next number is worked out, that a counter
never goes down, and what the app does when the server answers with another
number. The rest reads the page: the old plain "new" forms are gone.

"""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import number_guard  # noqa: E402
from test_auth_refresh_rules import _fn  # noqa: E402
from page_helpers import DASHBOARD as _REPO_DASHBOARD, _extract  # noqa: E402

DASHBOARD = Path(os.environ.get("CMP_DASHBOARD") or _REPO_DASHBOARD)

VARS = ["_NUM_KIND", "_numFloor"]
FUNCTIONS = ["_numList", "_numLargest", "_numCounter", "_numRaise", "_numNext", "_numFromLive", "_numStoreList", "_numRepaint", "_numApplyServer",
             "nextInvNum", "nextQuoteNum", "nextJobNum", "nextReqNum", "invReadyToSend", "quoteNumberSettled", "sendQuoteEmail"]

PRELUDE = """
var USER_NS = 'u_qa__';
var __ls = {}, __lsBroken = false, __toasts = [], __repaints = [];
var localStorage = {
  getItem: function(k) { return Object.prototype.hasOwnProperty.call(__ls, k) ? __ls[k] : null; },
  setItem: function(k, v) { if (__lsBroken) throw new Error('quota'); __ls[k] = String(v); }
};
var INVOICES = [], QUOTES = [], JOBS = [], REQUESTS = [];
var LS_INV_KEY = 'ls_inv', LS_JOBS_KEY = 'ls_jobs', LS_QUOTES_KEY = 'ls_quotes', LS_REQS_KEY = 'ls_reqs';
var _syncSnapshot = { invoices: {}, quotes: {}, jobs: {}, requests: {} };
var __replacer;
function _obxLsReplacer() { return __replacer; }
function t(k) { return '[' + k + '] {old} -> {new} | {list}'; }
var __scrolled = [];
var window = { Studio: { toast: function(o) { __toasts.push(o); } }, scrollY: 0, scrollTo: function(x, y) { __scrolled.push(y); } };
function showToast(m) { __toasts.push({ title: m }); }
var __view = 'invoices', __focusInView = false, __box = { scrollTop: 0 };
var __quotesView = { scrollTop: 0, contains: function() { return __focusInView; }, querySelector: function() { return __box; } };
var document = { querySelector: function() { return { dataset: { view: __view } }; }, getElementById: function() { return __quotesView; }, activeElement: { tagName: 'INPUT' } };
// what a send needs
var API_URL = 'http://api', CURRENT_USER = { access_token: 'tok' }, _serverKnown = { quotes: new Set(), invoices: new Set() };
var __flushes = 0, __gets = [], __fresh = null, __sentQuote = null;
function bgSyncFlush() { __flushes++; }
function apiCall(method, path) { __gets.push(method + ' ' + path); return Promise.resolve(__fresh); }
function _isApiErrMarker(r) { return !!(r && r.__err); }
function _invRepaintDetail() {}
function _doSendQuoteEmail(q) { __sentQuote = { num: q.quoteNum, token: q.public_token || '' }; }
var invSubView = 'detail', quoteSubView = 'list', jobSubView = 'list', reqSubView = 'list';
function invPollRerender() { __repaints.push('invoices'); }
function renderQuotes() { __repaints.push('quotes'); }
function jobsSafeRerender() { __repaints.push('jobs'); }
function reqSafeRerender() { __repaints.push('requests'); }
function synced(entity, rec) { _syncSnapshot[entity][rec.id] = JSON.stringify(rec); }
function counter(store) { return __ls[USER_NS + store]; }
"""


@pytest.fixture(scope="module")
def page_text():
    return DASHBOARD.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def run(page_text):
    node = shutil.which("node")
    if not node:
        if os.environ.get("CI"):
            pytest.fail("node is required on CI: these are the only unit tests of how the app numbers a new record")
        pytest.skip("node not installed")
    lines = page_text.split("\n")
    source = ("\n".join(_extract(lines, n, "var") for n in VARS) + "\n"
              + "\n".join(_fn(lines, n) for n in FUNCTIONS) + "\n")

    def _run(body, wait=False):
        """`wait`: the body returns a promise; its value is what comes back."""
        call = "(function(){\n" + body + "\n})()"
        # exit at once: a send leaves a 15 s timer running, and node would wait for it
        tail = ("Promise.resolve(" + call + ").then(function(v){ console.log(JSON.stringify(v)); process.exit(0); });" if wait
                else "console.log(JSON.stringify(" + call + "));")
        p = subprocess.run([node, "-"], input=PRELUDE + source + "\n" + tail + "\n", capture_output=True, text=True, timeout=60)
        assert p.returncode == 0, p.stderr[-2000:]
        return json.loads(p.stdout.strip().splitlines()[-1])
    return _run


# ── The next number ───────────────────────────────────────────────────────────

def test_the_first_record_on_an_empty_device_is_number_one(run):
    assert run("return [nextInvNum(), nextQuoteNum(), nextJobNum(), nextReqNum()];") == [1, 1, 1, 1]


def test_the_next_number_is_above_everything_in_memory(run):
    """A teammate's record that arrived live counts at once, not at the next refresh."""
    out = run("""
      INVOICES = [{ id: 'a', invoiceNum: 12 }, { id: 'b', invoiceNum: 40 }, { id: 'c' }, null, { id: 'd', invoiceNum: 'x' }];
      var first = nextInvNum();
      INVOICES.push({ id: 'mate', invoiceNum: 57 });          // arrives while this device's counter says 41
      return [first, nextInvNum(), counter('cmp_invoice_seq')];
    """)
    assert out == [41, 58, "58"]


def test_a_number_handed_out_is_not_handed_out_again_when_its_record_is_gone(run):
    """Delete the newest record: the next one takes the following number (a gap), never the same one."""
    out = run("""
      INVOICES = [{ id: 'a', invoiceNum: 1234 }];
      var made = nextInvNum(); INVOICES.push({ id: 'new', invoiceNum: made });
      INVOICES.pop();                                          // deleted
      return [made, nextInvNum()];
    """)
    assert out == [1235, 1236]


def test_a_second_tab_cannot_hand_out_the_first_tabs_number(run):
    """Two tabs share the browser's storage and nothing else. The second tab used to reset the shared counter to its own list."""
    out = run("""
      var listAtLoad = [{ id: 'a', invoiceNum: 1234 }];
      INVOICES = listAtLoad.slice();
      var a1 = nextInvNum(); INVOICES.push({ id: 'a-new', invoiceNum: a1 });      // tab A
      INVOICES = listAtLoad.slice(); _numFloor = {};                              // tab B: its own memory, the same storage
      var b1 = nextInvNum();
      INVOICES = listAtLoad.concat([{ id: 'a-new', invoiceNum: a1 }]); _numFloor = {};   // back in tab A
      return [a1, b1, nextInvNum()];
    """)
    assert out == [1235, 1236, 1237]


def test_sample_records_do_not_count(run):
    out = run("""
      INVOICES = [{ id: 'a', invoiceNum: 7 }, { id: 's1', invoiceNum: 9901, _sample: true }, { id: 's2', invoiceNum: 9903, _sample: true }];
      QUOTES = [{ id: 'qs', quoteNum: 9902, _sample: true }];
      return [nextInvNum(), nextQuoteNum()];
    """)
    assert out == [8, 1]


def test_a_counter_is_never_lowered(run):
    out = run("""
      _numRaise('invoices', 50);
      _numRaise('invoices', 12); _numRaise('invoices', 0); _numRaise('invoices', 'abc'); _numRaise('invoices', -3); _numRaise('nope', 99);
      return [counter('cmp_invoice_seq'), _numCounter('invoices'), nextInvNum(), Object.keys(__ls).length];
    """)
    assert out == ["50", 50, 51, 1]


def test_each_kind_counts_by_itself(run):
    out = run("""
      INVOICES = [{ id: 'i', invoiceNum: 30 }]; QUOTES = [{ id: 'q', quoteNum: 4 }]; JOBS = [{ id: 'j', jobNum: 9 }]; REQUESTS = [{ id: 'r', reqNum: 2 }];
      return [nextInvNum(), nextQuoteNum(), nextJobNum(), nextReqNum(), __ls];
    """)
    assert out[:4] == [31, 5, 10, 3]
    assert out[4] == {"u_qa__cmp_invoice_seq": "31", "u_qa__cmp_quote_seq": "5", "u_qa__cmp_job_seq": "10", "u_qa__cmp_request_seq": "3"}


def test_the_old_counters_are_not_read(run):
    """A page loaded before this rule still lowers the old keys every minute, and sample data left them at 9903."""
    out = run("""
      __ls[USER_NS + 'cmp_invoice_num'] = '9903'; __ls[USER_NS + 'cmp_quote_num'] = '9902';
      __ls[USER_NS + 'cmp_job_num'] = '9903'; __ls[USER_NS + 'cmp_request_num'] = '77';
      INVOICES = [{ id: 'a', invoiceNum: 3 }];
      return [nextInvNum(), nextQuoteNum(), nextJobNum(), nextReqNum()];
    """)
    assert out == [4, 1, 1, 1]


def test_a_browser_that_cannot_store_still_counts_up(run):
    out = run("__lsBroken = true; return [nextInvNum(), nextInvNum(), nextInvNum(), Object.keys(__ls).length];")
    assert out == [1, 2, 3, 0]


# ── The server's answer ───────────────────────────────────────────────────────

APPLY = """
  var rec = { id: 'new', invoiceNum: 12, status: 'draft', subject: 'Deck' };
  INVOICES = [{ id: 'a', invoiceNum: 12 }, rec];
  synced('invoices', rec);
  _numRaise('invoices', 12);
"""


def test_the_servers_number_goes_on_the_record_the_baseline_the_device_and_the_counter(run):
    out = run(APPLY + """
      var n = _numApplyServer([{ entity: 'invoices', id: 'new', from: 12, to: 15 }]);
      return { n: n, live: rec.invoiceNum, sameObject: INVOICES[1] === rec, base: JSON.parse(_syncSnapshot.invoices['new']).invoiceNum,
               clean: _syncSnapshot.invoices['new'] === JSON.stringify(rec), stored: JSON.parse(__ls.ls_inv)[1].invoiceNum,
               counter: counter('cmp_invoice_seq'), next: nextInvNum(), toasts: __toasts, repaints: __repaints };
    """)
    assert out["n"] == 1 and out["live"] == 15 and out["sameObject"] is True
    assert out["base"] == 15 and out["clean"] is True                # the record does not read as unsent
    assert out["stored"] == 15 and out["counter"] == "15" and out["next"] == 16
    assert len(out["toasts"]) == 1
    assert out["toasts"][0]["title"] == "[num_taken_one] INV-12 -> INV-15 | {list}" and out["toasts"][0]["kind"] == "info"
    assert out["repaints"] == ["invoices"]


def test_the_same_answer_twice_tells_the_person_once(run):
    """A re-send that was already on its way gets the same answer."""
    out = run(APPLY + """
      var one = _numApplyServer([{ entity: 'invoices', id: 'new', from: 12, to: 15 }]);
      var two = _numApplyServer([{ entity: 'invoices', id: 'new', from: 12, to: 15 }]);
      return [one, two, __toasts.length, rec.invoiceNum];
    """)
    assert out == [1, 0, 1, 15]


def test_a_record_edited_again_meanwhile_gets_the_number_and_stays_unsent(run):
    out = run(APPLY + """
      rec.subject = 'Deck and stairs';                              // typed while the save was on its way
      _numApplyServer([{ entity: 'invoices', id: 'new', to: 15 }]);
      var base = JSON.parse(_syncSnapshot.invoices['new']);
      return [rec.invoiceNum, rec.subject, base.invoiceNum, base.subject, _syncSnapshot.invoices['new'] === JSON.stringify(rec)];
    """)
    assert out == [15, "Deck and stairs", 15, "Deck", False]


def test_a_record_that_is_no_longer_on_the_device_still_moves_the_counter(run):
    out = run("""
      synced('quotes', { id: 'gone', quoteNum: 5 });
      var n = _numApplyServer([{ entity: 'quotes', id: 'gone', to: 9 }]);
      return [n, counter('cmp_quote_seq'), JSON.parse(_syncSnapshot.quotes.gone).quoteNum, __toasts.length, nextQuoteNum()];
    """)
    assert out == [0, "9", 9, 0, 10]


def test_several_at_once_are_one_message_and_each_kind_is_stored_and_repainted(run):
    out = run("""
      INVOICES = [{ id: 'i1', invoiceNum: 3 }]; QUOTES = [{ id: 'q1', quoteNum: 3 }]; JOBS = [{ id: 'j1', jobNum: 3 }]; REQUESTS = [{ id: 'r1', reqNum: 3 }];
      __view = 'quotes';
      var n = _numApplyServer([{ entity: 'invoices', id: 'i1', to: 8 }, { entity: 'quotes', id: 'q1', to: 6 }, { entity: 'jobs', id: 'j1', to: 4 }, { entity: 'requests', id: 'r1', to: 9 }]);
      return { n: n, nums: [INVOICES[0].invoiceNum, QUOTES[0].quoteNum, JOBS[0].jobNum, REQUESTS[0].reqNum], toasts: __toasts, repaints: __repaints,
               stored: [JSON.parse(__ls.ls_inv)[0].invoiceNum, JSON.parse(__ls.ls_quotes)[0].quoteNum, JSON.parse(__ls.ls_jobs)[0].jobNum, JSON.parse(__ls.ls_reqs)[0].reqNum] };
    """)
    assert out["n"] == 4 and out["nums"] == [8, 6, 4, 9] and out["stored"] == [8, 6, 4, 9]
    assert len(out["toasts"]) == 1 and out["toasts"][0]["title"] == "[num_taken_many] {old} -> {new} | INV-8, QT-6, JOB-4, REQ-9"
    assert out["repaints"] == ["quotes"]                              # only the screen that is showing


def test_a_record_that_had_no_number_is_named_without_an_old_one(run):
    out = run("""
      INVOICES = [{ id: 'i1' }];
      _numApplyServer([{ entity: 'invoices', id: 'i1', to: 8 }]);
      return [INVOICES[0].invoiceNum, __toasts[0].title];
    """)
    assert out == [8, "[num_taken_many] {old} -> {new} | INV-8"]


@pytest.mark.parametrize("answer", [
    "null", "[]", "'x'", "[null]", "[{}]", "[{ entity: 'invoices' }]", "[{ entity: 'invoices', id: 'a' }]",
    "[{ entity: 'invoices', id: 'a', to: 0 }]", "[{ entity: 'invoices', id: 'a', to: 'abc' }]", "[{ entity: 'invoices', id: 'a', to: -4 }]",
    "[{ entity: 'clients', id: 'a', to: 9 }]", "[{ entity: 'constructor', id: 'a', to: 9 }]", "[{ entity: '__proto__', id: 'a', to: 9 }]",
])
def test_an_answer_that_names_nothing_usable_changes_nothing(run, answer):
    out = run("""
      INVOICES = [{ id: 'a', invoiceNum: 12 }];
      var n = _numApplyServer(%s);
      return [n, INVOICES[0].invoiceNum, __toasts.length, Object.keys(__ls).length];
    """ % answer)
    assert out == [0, 12, 0, 0]


def test_a_form_or_a_workspace_is_not_repainted_under_the_person(run):
    out = run("""
      INVOICES = [{ id: 'i1', invoiceNum: 3 }]; QUOTES = [{ id: 'q1', quoteNum: 3 }]; JOBS = [{ id: 'j1', jobNum: 3 }];
      invSubView = 'form'; _numApplyServer([{ entity: 'invoices', id: 'i1', to: 8 }]);
      __view = 'quotes'; quoteSubView = 'form'; _numApplyServer([{ entity: 'quotes', id: 'q1', to: 8 }]);
      __view = 'jobs'; jobSubView = 'workspace'; _numApplyServer([{ entity: 'jobs', id: 'j1', to: 8 }]);
      return [__repaints, INVOICES[0].invoiceNum, QUOTES[0].quoteNum, JOBS[0].jobNum];
    """)
    assert out == [[], 8, 8, 8]


# ── Where it is wired ─────────────────────────────────────────────────────────

def test_the_four_kinds_are_the_servers_four_kinds(run):
    kinds = run("var o = {}; Object.keys(_NUM_KIND).forEach(function(k) { o[k] = _NUM_KIND[k].key; }); return o;")
    assert kinds == {table: key for table, (key, _col) in number_guard.NUMBERED.items()}


def test_every_factory_takes_its_number_from_the_one_rule(page_text):
    lines = page_text.split("\n")
    for fn, entity in (("nextInvNum", "invoices"), ("nextQuoteNum", "quotes"), ("nextJobNum", "jobs"), ("nextReqNum", "requests")):
        assert "return _numNext('%s');" % entity in _fn(lines, fn), fn
    for factory, call in (("mkInvoice", "nextInvNum()"), ("mkQuote", "nextQuoteNum()"), ("mkJob", "nextJobNum()"), ("mkReq", "nextReqNum()")):
        assert call in _fn(lines, factory), factory


def test_a_counter_is_written_in_one_place_and_never_from_a_loaded_list(page_text):
    code = "\n".join(line for line in page_text.split("\n") if not line.lstrip().startswith("//"))
    assert code.count("localStorage.setItem(USER_NS + kind.store") == 1
    assert "localStorage.setItem(USER_NS + kind.store" in _fn(page_text.split("\n"), "_numRaise")
    # the four counter names appear once each, in the table
    for store in ("cmp_invoice_seq", "cmp_quote_seq", "cmp_job_seq", "cmp_request_seq"):
        assert code.count(store) == 1, store
    # the old counters and the refresh that reset them are gone
    for gone in ("cmp_invoice_num", "cmp_quote_num", "cmp_job_num", "cmp_request_num",
                 "LS_INV_NUM_KEY", "LS_QUOTE_NUM_KEY", "LS_JOB_NUM_KEY", "LS_REQ_NUM_KEY", "_maxInv", "_maxQt", "_maxJob", "_maxReq"):
        assert gone not in code, gone
    assert "_numRaise(" not in _fn(page_text.split("\n"), "loadFromBackend")


def test_a_save_applies_the_servers_numbers_after_its_baseline_is_written(page_text):
    sync = _fn(page_text.split("\n"), "bgSync")
    assert sync.count("_numApplyServer(result.renumbered)") == 1 and sync.count("_numApplyServer(retry.renumbered)") == 1
    # each is a statement of its own, beside the kept-payment call it follows (not behind a condition)
    assert re.search(r"\n      _invKeepServerPayment\(result\.kept_paid\);[^\n]*\n      _numApplyServer\(result\.renumbered\);", sync)
    assert re.search(r"\n      _invKeepServerPayment\(retry\.kept_paid\);\n      _numApplyServer\(retry\.renumbered\);", sync)
    assert sync.index("_commitSyncSnapshot(payload, result.rejected)") < sync.index("_numApplyServer(result.renumbered)")
    assert sync.index("_commitSyncSnapshot(payload, retry.rejected)") < sync.index("_numApplyServer(retry.renumbered)")


def test_what_goes_to_a_client_names_the_invoice_by_the_stored_number(run):
    """The copy a send works from can still carry the first number; the server's copy decides."""
    out = run("""
      var live = { id: 'new', invoiceNum: 12 }, copy = { id: 'new', invoiceNum: 12 };
      INVOICES = [{ id: 'a', invoiceNum: 12 }, live];
      __fresh = { id: 'new', invoiceNum: 15, public_token: 'tok64' };
      return invReadyToSend(copy).then(function(ok) { return [ok, copy.invoiceNum, live.invoiceNum, copy.public_token, __flushes, __gets, __toasts.length]; });
    """, wait=True)
    assert out == [True, 15, 15, "tok64", 1, ["GET /api/invoices/new"], 1]


def test_a_send_changes_nothing_when_the_numbers_agree_or_the_server_did_not_answer(run):
    out = run("""
      var a = { id: 'a', invoiceNum: 12 }, b = { id: 'b', invoiceNum: '14' }, c = { id: 'c', invoiceNum: 20 };
      INVOICES = [a, b, c];
      __fresh = { id: 'a', invoiceNum: 12, public_token: 't' };
      return invReadyToSend(a).then(function() { __fresh = { id: 'b', invoiceNum: 14, public_token: 't' }; return invReadyToSend(b); })
        .then(function() { __fresh = null; return invReadyToSend(c); })
        .then(function(ok) { return [a.invoiceNum, b.invoiceNum, c.invoiceNum, ok, __toasts.length]; });
    """, wait=True)
    assert out == [12, "14", 20, False, 0]


def test_a_quote_the_server_holds_is_sent_at_once_and_a_new_one_waits_for_its_save(run):
    out = run("""
      var held = { id: 'q-held', quoteNum: 5 }, fresh = { id: 'q-new', quoteNum: 8 }, copy = { id: 'q-new', quoteNum: 8 };
      QUOTES = [held, fresh];
      _serverKnown.quotes.add('q-held');
      var t0 = Date.now(), log = {};
      return quoteNumberSettled(held, 4000).then(function() {
        log.heldMs = Date.now() - t0; log.heldFlushes = __flushes;
        // the save of the new quote lands 250 ms from now, under another number
        setTimeout(function() { fresh.quoteNum = 9; _serverKnown.quotes.add('q-new'); }, 250);
        t0 = Date.now();
        return quoteNumberSettled(copy, 4000);
      }).then(function() {
        log.newMs = Date.now() - t0; log.flushes = __flushes; log.copy = copy.quoteNum;
        var never = { id: 'q-offline', quoteNum: 3 }; QUOTES.push(never); t0 = Date.now();
        return quoteNumberSettled(never, 300).then(function() { log.capMs = Date.now() - t0; log.never = never.quoteNum; return log; });
      });
    """, wait=True)
    assert out["heldMs"] < 60 and out["heldFlushes"] == 0            # nothing to wait for
    assert 200 <= out["newMs"] < 1500 and out["flushes"] >= 1 and out["copy"] == 9   # waited for the save; the copy carries the settled number
    assert 280 <= out["capMs"] < 1200 and out["never"] == 3          # offline: it goes after the wait, with the number it has


def test_a_quote_email_names_the_quote_by_the_stored_number(run):
    out = run("""
      var live = { id: 'q-new', quoteNum: 8, client: { email: 'c@example.com' } };
      QUOTES = [{ id: 'q-a', quoteNum: 8 }, live];
      _serverKnown.quotes.add('q-new');
      __fresh = { id: 'q-new', quoteNum: 9, public_token: 'tok64' };
      sendQuoteEmail(live);
      return new Promise(function(r) { setTimeout(function() { r([__sentQuote, live.quoteNum, __gets, __toasts.length]); }, 80); });
    """, wait=True)
    assert out == [{"num": 9, "token": "tok64"}, 9, ["GET /api/quotes/q-new"], 1]


def test_a_number_the_device_holds_as_text_is_the_same_number(run):
    """No change and no message saying INV-12 was saved as INV-12."""
    out = run("""
      INVOICES = [{ id: 'a', invoiceNum: '12' }];
      var n = _numApplyServer([{ entity: 'invoices', id: 'a', from: 12, to: 12 }]);
      return [n, INVOICES[0].invoiceNum, __toasts.length];
    """)
    assert out == [0, "12", 0]


def test_a_form_that_holds_a_copy_never_writes_a_number_back(run):
    """The request form saves its own copy over the record; the server may have settled the number meanwhile."""
    out = run("""
      var live = { id: 'r1', reqNum: 6, title: 'as stored' }, copy = { id: 'r1', reqNum: 5, title: 'edited in the form' };
      REQUESTS = [{ id: 'r0', reqNum: 5 }, live];
      var same = _numFromLive('requests', copy) === copy;
      var gone = _numFromLive('requests', { id: 'r-gone', reqNum: 5 });
      var bare = { id: 'r9', title: 'no number yet' }; REQUESTS.push(bare);
      var keep = _numFromLive('requests', { id: 'r9', reqNum: 4 });
      var self = _numFromLive('requests', live);
      return [same, copy.reqNum, copy.title, gone.reqNum, keep.reqNum, self.reqNum, _numFromLive('nope', copy).reqNum];
    """)
    assert out == [True, 6, "edited in the form", 5, 4, 6, 6]


def test_the_request_form_takes_the_number_from_the_live_record_on_its_save(page_text):
    form = _fn(page_text.split("\n"), "renderReqForm")
    assert form.count("_numFromLive('requests', req)") == 1
    assert "REQUESTS[idx]=req;" not in form and "REQUESTS[idx] = req;" not in form


def test_the_quotes_repaint_never_wipes_a_field_and_keeps_the_scroll_position(run):
    out = run("""
      QUOTES = [{ id: 'q1', quoteNum: 3 }, { id: 'q2', quoteNum: 4 }];
      __view = 'quotes'; quoteSubView = 'list';
      __focusInView = true;                                            // typing in the list's search box
      _numApplyServer([{ entity: 'quotes', id: 'q1', to: 8 }]);
      var whileTyping = __repaints.slice();
      __focusInView = false; quoteSubView = 'detail'; __box.scrollTop = 300; window.scrollY = 120;
      renderQuotes = function() { __repaints.push('quotes'); __box.scrollTop = 0; };   // a repaint starts at the top
      _numApplyServer([{ entity: 'quotes', id: 'q2', to: 9 }]);
      return [whileTyping, QUOTES[0].quoteNum, __repaints, __box.scrollTop, __scrolled];
    """)
    assert out == [[], 8, ["quotes"], 300, [120]]


def test_the_device_list_is_stored_without_bytes_the_outbox_holds(run):
    """Invoices and jobs are written through the same filter their own saves use."""
    out = run("""
      __replacer = function(k, v) { return k === 'bytes' ? undefined : v; };
      INVOICES = [{ id: 'i1', invoiceNum: 3, attachments: [{ id: 'f', bytes: 'AAAA' }] }];
      JOBS = [{ id: 'j1', jobNum: 3, photos: [{ id: 'p', bytes: 'BBBB' }] }];
      _numApplyServer([{ entity: 'invoices', id: 'i1', to: 8 }, { entity: 'jobs', id: 'j1', to: 9 }]);
      return [__ls.ls_inv.indexOf('AAAA'), __ls.ls_jobs.indexOf('BBBB'), JSON.parse(__ls.ls_inv)[0].invoiceNum, JSON.parse(__ls.ls_jobs)[0].jobNum];
    """)
    assert out == [-1, -1, 8, 9]


def test_the_backup_import_reports_renumbered_records(page_text):
    i = page_text.index("var failed = [], keptPaid = 0;")
    block = page_text[i:i + 2800]
    assert "res.renumbered" in block and "stg_import_renumbered_one" in block and "stg_import_renumbered_many" in block
    assert "renumbered ? 7000" in block


def test_every_new_message_exists_in_both_languages(page_text):
    for key in ("num_taken_one", "num_taken_many", "stg_import_renumbered_one", "stg_import_renumbered_many"):
        found = re.findall(r"\b" + key + r"\s*:\s*'([^']*)'", page_text)
        assert len(found) == 2 and found[0] != found[1], key
    for key, holes in (("num_taken_one", ("{old}", "{new}")), ("num_taken_many", ("{list}",)), ("stg_import_renumbered_many", ("{n}",))):
        for text in re.findall(r"\b" + key + r"\s*:\s*'([^']*)'", page_text):
            assert all(h in text for h in holes), (key, text)


# ── The old plain forms are gone ──────────────────────────────────────────────

def test_the_forms_open_only_a_record_that_exists(page_text):
    lines = page_text.split("\n")
    quote_form, invoice_form = _fn(lines, "renderQuoteForm"), _fn(lines, "renderInvForm")
    assert "mkQuote(" not in quote_form and "mkInvoice(" not in invoice_form        # neither makes a record, so neither takes a number
    assert "QUOTES.push(quote)" not in quote_form.split("_renderAiDocButton")[0]     # nothing is put in the list when the form opens
    # each form opens a draft of a stored record, and goes back to the list when there is none (test_form_drafts.py)
    assert "var _d = _formOpen('quotes', id);" in quote_form and "if(!_d){goQuoteList();return;}" in quote_form
    assert "var _d = _formOpen('invoices', editId);" in invoice_form and "if (!_d) { goInvList(); return; }" in invoice_form
    opener = _fn(lines, "_formOpen")
    assert "if (!live) return null;" in opener and "mkQuote(" not in opener and "mkInvoice(" not in opener


def test_no_new_button_can_open_a_plain_form(page_text):
    code = "\n".join(line for line in page_text.split("\n") if not line.lstrip().startswith("//"))
    for gone in ("goQuoteForm(null)", "goInvForm(null)", "goReqForm(null)", "goInvPicker", "renderInvPicker", "invPickerClient",
                 "_pendingNewQuoteId", "_cleanGhostQuote"):
        assert gone not in code, gone
    assert "invSubView==='picker'" not in code and "invSubView === 'picker'" not in code
    # every call that opens the quote or invoice form passes a record's id
    for call in re.findall(r"\bgoQuoteForm\(([^)]*)\)", code) + re.findall(r"\bgoInvForm\(([^)]*)\)", code):
        assert call.strip() not in ("", "null", "undefined", "0", "''", '""'), call
    assert code.count("openQuoteWizard()") >= 4 and code.count("openInvoiceWizard()") >= 2 and code.count("openRequestWizard()") >= 3


def test_nothing_removes_a_quote_from_the_list_without_deleting_it_on_the_server(page_text):
    """The old Cancel spliced the unsaved quote out locally and sent no delete, so a synced one came back."""
    code = page_text
    for m in re.finditer(r"QUOTES\.splice\(", code):
        window = code[max(0, m.start() - 1500): m.end() + 1500]
        assert "bgDelete('quotes'" in window, code[m.start() - 200: m.end() + 100]
