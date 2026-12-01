"""

Both forms used to edit the stored record itself, so Cancel had nothing to throw
away: what was typed stayed on the record and the next save from anywhere sent it
(measured: a typed quote title; an invoice set to Paid with a new price). A form
now works on its own draft, and Save stores the record as it is stored at that
moment plus only the fields the person changed.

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

from test_auth_refresh_rules import _fn  # noqa: E402
from page_helpers import DASHBOARD as _REPO_DASHBOARD, _extract  # noqa: E402

DASHBOARD = Path(os.environ.get("CMP_DASHBOARD") or _REPO_DASHBOARD)

BLOCK_START = "// ── Edit forms work on a draft "
BLOCK_END = "// The server-owned fields of a record as this device last synced it"

PRELUDE = """
var QUOTES = [], INVOICES = [];
var __saves = [], __toasts = [], __apis = [], __forgot = [], __settingsSaves = 0, __canEdit = true, __views = [], __timers = [], __renders = [];
function saveQuotes() { __saves.push({ k: 'quotes', list: JSON.parse(JSON.stringify(QUOTES)) }); }
function saveInvoices() { __saves.push({ k: 'invoices', list: JSON.parse(JSON.stringify(INVOICES)) }); }
function _canEditOrWarn(k) { if (!__canEdit) __toasts.push('denied:' + k); return __canEdit; }
function showToast(m) { __toasts.push(m); }
function t(k) { return k + ' {name}'; }
var window = { Studio: { toast: function(o) { __toasts.push(o); } } };
function switchView(v) { __views.push(v); }
var __canView = true;
function _canViewSection() { return __canView; }
var quoteSubView = 'list', quoteActiveId = null, invSubView = 'list', invActiveId = null;
function renderQuotes() { __renders.push('quotes:' + quoteSubView + ':' + quoteActiveId); }
function renderInvoices() { __renders.push('invoices:' + invSubView + ':' + invActiveId); }
function apiCall(m, p, b) { __apis.push(m + ' ' + p + ' ' + (b && b.storage_path)); }
var SETTINGS = {};
function saveSettings() { __settingsSaves++; }
var _NUM_KIND = { invoices: { key: 'invoiceNum', prefix: 'INV-' }, quotes: { key: 'quoteNum', prefix: 'QT-' }, jobs: { key: 'jobNum', prefix: 'JOB-' } };
var REQUESTS = [], ESTIMATES = [], jobSubView = 'list', jobActiveId = null;
function saveJobs() { __saves.push({ k: 'jobs', list: JSON.parse(JSON.stringify(JOBS)) }); }
function renderJobs() { __renders.push('jobs:' + jobSubView + ':' + jobActiveId); }
var _reqPendingFiles = {}, __pendingNotified = 0;
var _dirtyIds = { jobs: new Set() }, _pendingSync = { jobs: 0 }, __taken = [], __loads = 0, __pending = {};
var _rtTakePendingJob = function(id) { __taken.push(id); if (__pending[id]) { JOBS = JOBS.map(function(j) { return j.id === id ? __pending[id] : j; }); } return __pending[id] || null; };
function loadFromBackend() { __loads++; }
function _reqPendingClear(k) { delete _reqPendingFiles[k]; }
function _reqPendingNotify() { __pendingNotified++; }
function job(over) { var j = { id: 'j1', jobNum: 101, title: 'Kitchen', status: 'upcoming', client: { name: 'Marta', company: 'Rivera', propertyAddress: '12 Elm' }, salesperson: 'Sam',
  lineItems: [{ id: 'la', name: 'Labor', qty: 1, unitPrice: 100 }, { id: 'lb', name: 'Tile', qty: 2, unitPrice: 30 }], attachments: [], internalNotes: 'notes',
  phases: [], punchItems: [], billing: { remindToInvoice: true, splitInvoices: false }, schedule: { startDate: '2026-11-20' } };
  Object.keys(over || {}).forEach(function(k) { j[k] = over[k]; }); return j; }
var _obxLive = {}, _obxSending = {}, _obxMirror = {}, __refs = {}, __dropped = [], __deleted = [], __inUse = {}, JOBS = [];
function _obxPathInUse(p) { return !!__inUse[p]; }
function invIsOverdue() { return false; }
function _obxRefsById(id) { return __refs[id] || []; }
function _obxDrop(id) { __dropped.push(id); }
function _obxDeleteStored(p) { if (p) __deleted.push(p); }
function _obxForget(a) { __forgot.push(a.id + ':' + (a.storagePath || '')); }
function setTimeout(fn, ms) { __timers.push({ fn: fn, ms: ms }); return __timers.length; }
var __drawerClosed = 0, __toastNodes = [];
function _closeMenuDrawer() { __drawerClosed++; }
var document = { querySelectorAll: function() { return __toastNodes; } };
function scroller(top) { var s = { scrollTop: top || 0, handlers: [], addEventListener: function(n, fn) { s.handlers.push(fn); } }; return s; }
function quote(over) { var q = { id: 'q1', quoteNum: 6, title: 'Deck', status: 'draft', client: { company: 'Rivera', email: 'r@x.com' },
  lineItems: [{ id: 'l1', name: 'Framing', qty: 1, unitPrice: 250 }], attachments: [], images: [], clientMessage: '' };
  Object.keys(over || {}).forEach(function(k) { q[k] = over[k]; }); return q; }
function invoice(over) { var i = { id: 'i1', invoiceNum: 1042, status: 'sent', dateSent: '2026-11-02', client: { company: 'Rivera' },
  lineItems: [{ id: 'l1', name: 'Labor', qty: 1, unitPrice: 100 }], attachments: [], subject: 'Kitchen' };
  Object.keys(over || {}).forEach(function(k) { i[k] = over[k]; }); return i; }
"""


@pytest.fixture(scope="module")
def page_text():
    return DASHBOARD.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def run(page_text):
    node = shutil.which("node")
    if not node:
        if os.environ.get("CI"):
            pytest.fail("node is required on CI: these are the only unit tests of what an edit form's Save stores")
        pytest.skip("node not installed")
    lines = page_text.split("\n")
    block = page_text[page_text.index(BLOCK_START):page_text.index(BLOCK_END)]
    source = "\n".join([block, _extract(lines, "INV_PAID_KEYS", "var"), _fn(lines, "invKeepArrivedPayment"), _fn(lines, "invUnmarkPaid"), _fn(lines, "_obxAbandon")])

    def _run(body):
        p = subprocess.run([node, "-"], input=PRELUDE + source + "\nconsole.log(JSON.stringify((function(){\n" + body + "\n})()));\n",
                           capture_output=True, text=True, timeout=60)
        assert p.returncode == 0, p.stderr[-2000:]
        return json.loads(p.stdout.strip().splitlines()[-1])
    return _run


# ── What Save stores ──────────────────────────────────────────────────────────

def test_a_field_the_person_did_not_touch_keeps_what_is_stored_now(run):
    out = run("""
      var base = quote(), rec = quote({ title: 'New deck' });
      var live = quote({ clientMessage: 'from a teammate', status: 'approved', quoteNum: 9 });
      return _formMerge(base, rec, live, ['attachments', 'images']);
    """)
    assert out["title"] == "New deck"                               # changed here
    assert out["clientMessage"] == "from a teammate" and out["status"] == "approved"   # arrived meanwhile
    assert out["quoteNum"] == 9                                     # a number is never the form's to change


def test_a_field_the_person_changed_wins_over_what_arrived(run):
    out = run("""
      return _formMerge(quote(), quote({ title: 'Mine' }), quote({ title: 'Theirs' }), []);
    """)
    assert out["title"] == "Mine"


def test_the_client_block_is_merged_field_by_field(run):
    out = run("""
      var rec = quote(); rec.client.company = 'Rivera Homes LLC';
      var live = quote(); live.client.email = 'new@x.com'; live.client.phone = '555';
      return _formMerge(quote(), rec, live, []).client;
    """)
    assert out == {"company": "Rivera Homes LLC", "email": "new@x.com", "phone": "555"}


def test_a_field_removed_in_the_form_is_removed_and_one_that_only_exists_stored_stays(run):
    out = run("""
      var base = invoice({ payment: { method: 'check', reference: '7' } }), rec = invoice();
      var live = invoice({ payment: { method: 'check', reference: '7' }, public_token: 'abc' });
      var m = _formMerge(base, rec, live, ['attachments']);
      return ['payment' in m, m.public_token];
    """)
    assert out == [False, "abc"]


def test_the_same_value_is_the_same_whatever_order_its_keys_were_written_in(run):
    out = run("""
      return [_formSame({ a: 1, b: { c: 2, d: [1, 2] } }, { b: { d: [1, 2], c: 2 }, a: 1 }), _formSame({ a: 1, b: undefined }, { a: 1 }),
              _formSame({ a: 1 }, { a: '1' }), _formSame([1, 2], [2, 1]), _formSame(undefined, null)];
    """)
    assert out == [True, True, False, False, False]


# ── Rows merged one by one (a job's line items) ───────────────────────────────

def test_rows_other_people_changed_added_or_deleted_survive_the_forms_save(run):
    out = run("""
      var base = [{ id: 'a', p: 1 }, { id: 'b', p: 2 }, { id: 'c', p: 3 }, { id: 'd', p: 4 }];
      var rec  = [{ id: 'a', p: 10 }, { id: 'b', p: 2 }, { id: 'd', p: 4 }, { id: 'n', p: 9 }];          // here: a changed, c deleted, n added
      var live = [{ id: 'a', p: 1 }, { id: 'b', p: 20 }, { id: 'c', p: 3 }, { id: 'x', p: 7 }];           // elsewhere: b changed, d deleted, x added
      return _formMergeRows(base, rec, live).map(function(r) { return r.id + ':' + r.p; });
    """)
    assert out == ["a:10", "b:20", "x:7", "n:9"]


def test_a_row_changed_on_both_sides_keeps_both_changes(run):
    """The form changes a line's price while the Budget tab changes that line's cost."""
    out = run("""
      var base = [{ id: 'a', unitPrice: 100, unitCost: 50, name: 'Labor' }];
      var rec  = [{ id: 'a', unitPrice: 150, unitCost: 50, name: 'Labor' }];
      var live = [{ id: 'a', unitPrice: 100, unitCost: 65, name: 'Labor', markup: 10 }];
      return _formMergeRows(base, rec, live);
    """)
    assert out == [{"id": "a", "unitPrice": 150, "unitCost": 65, "name": "Labor", "markup": 10}]


def test_rows_that_cannot_be_told_apart_are_taken_whole(run):
    out = run("""
      var noId = _formMergeRows([{ p: 1 }], [{ p: 2 }], [{ p: 1 }, { id: 'x', p: 7 }]);
      var twice = _formMergeRows([{ id: 'a', p: 1 }, { id: 'a', p: 2 }], [{ id: 'a', p: 5 }], [{ id: 'a', p: 1 }, { id: 'a', p: 2 }]);
      return [noId, twice];
    """)
    assert out == [[{"p": 2}], [{"id": "a", "p": 5}]]


def test_a_job_save_keeps_what_the_workspace_and_a_teammate_changed_meanwhile(run):
    out = run("""
      JOBS = [job()];
      var d = _formOpen('jobs', 'j1');
      d.rec.title = 'Typed'; d.rec.lineItems[0].unitPrice = 150; d.rec.client.company = 'Rivera Homes LLC';
      var now = job({ status: 'in-progress', internalNotes: 'teammate note', phases: [{ id: 'ph1' }], punchItems: [{ id: 'p1' }] });
      now.lineItems[1].unitPrice = 45; now.lineItems.push({ id: 'lc', name: 'Grout', qty: 1, unitPrice: 12 }); now.client.email = 'new@x.com';
      JOBS[0] = now;                                                    // a refresh brought all of that in while the form was open
      var saved = _formCommit('jobs');
      return [saved.title, saved.status, saved.internalNotes, saved.phases.length, saved.punchItems.length, saved.client,
              saved.lineItems.map(function(l) { return l.id + ':' + l.unitPrice; }), saved.jobNum, __saves.length, __saves[0].k, _formDraft.jobs];
    """)
    assert out == ["Typed", "in-progress", "teammate note", 1, 1, {"name": "Marta", "company": "Rivera Homes LLC", "propertyAddress": "12 Elm", "email": "new@x.com"},
                   ["la:150", "lb:45", "lc:12"], 101, 1, "jobs", None]


def test_what_a_box_only_shows_fills_a_blank_and_never_replaces_what_is_stored(run):
    out = run("""
      JOBS = [job({ title: '', salesperson: '', client: { name: 'Marta', company: '', propertyAddress: '' } }), job({ id: 'j2', jobNum: 102, title: '', salesperson: '' })];
      var fill = { title: 'Job #101', salesperson: 'Me', client: { company: 'Marta', propertyAddress: '9 Old Rd' } };
      _formOpen('jobs', 'j1');
      var a = _formCommit('jobs', null, fill);
      _formOpen('jobs', 'j2');
      JOBS[1] = job({ id: 'j2', jobNum: 102, title: 'A teammate named it', salesperson: 'Teammate' });
      var b = _formCommit('jobs', null, fill);
      return [a.title, a.salesperson, a.client, b.title, b.salesperson, b.client.company];
    """)
    assert out == ["Job #101", "Me", {"name": "Marta", "company": "Marta", "propertyAddress": "9 Old Rd"}, "A teammate named it", "Teammate", "Rivera"]


def test_a_block_an_old_job_lacked_is_stored_at_save(run):
    out = run("""
      var old = job(); delete old.client; delete old.billing; delete old.schedule;
      JOBS = [old];
      var d = _formOpen('jobs', 'j1');
      d.rec.client = { name: '', company: '' }; d.rec.billing = { remindToInvoice: true, splitInvoices: false }; d.rec.schedule = {};   // the form's first draw
      var first = _formChanged(d);
      _formSettled(d);
      var settled = _formChanged(d);
      var saved = _formCommit('jobs', null, { title: 'x', client: { company: '' }, billing: { remindToInvoice: true, splitInvoices: false }, schedule: {} });
      return [first, settled, saved.client, saved.billing, saved.schedule, saved.title];
    """)
    assert out == [True, False, {}, {"remindToInvoice": True, "splitInvoices": False}, {}, "Kitchen"]


def test_on_the_way_into_the_job_form_a_set_aside_teammate_change_is_taken_and_a_refresh_started(run):
    out = run("""
      JOBS = [job()];
      __pending.j1 = job({ internalNotes: 'teammate note' });
      _jobFormFresh('j1');
      var first = [__taken.slice(), JOBS[0].internalNotes, __timers.length];
      __timers[0].fn();
      _dirtyIds.jobs.add('j1');                                         // this device still has unsent work on the job
      _jobFormFresh('j1');
      _dirtyIds.jobs.clear(); _pendingSync.jobs = 1;                    // or a save of jobs is on its way
      _jobFormFresh('j1');
      return [first, __loads, __taken];
    """)
    assert out == [[["j1"], "teammate note", 1], 1, ["j1"]]


def test_a_plan_saved_from_the_form_keeps_each_installments_invoice(run):
    out = run("""
      var plan = { total: 200, installments: [{ id: 'i1', pct: 50 }, { id: 'i2', pct: 50 }] };
      JOBS = [job({ paymentPlan: plan })];
      var d = _formOpen('jobs', 'j1');
      d.rec.paymentPlan = { total: 200, installments: [{ id: 'i1', pct: 40 }, { id: 'i2', pct: 60 }] };       // configured in the form
      JOBS[0] = job({ paymentPlan: { total: 200, installments: [{ id: 'i1', pct: 50, invoiceId: 'inv-9' }, { id: 'i2', pct: 50 }] } });   // a teammate invoiced the first one meanwhile
      var saved = _formCommit('jobs');
      return saved.paymentPlan.installments;
    """)
    assert out == [{"id": "i1", "pct": 40, "invoiceId": "inv-9"}, {"id": "i2", "pct": 60}]


def test_a_job_form_left_another_way_can_be_reopened_and_cancel_drops_its_new_files(run):
    out = run("""
      JOBS = [job({ attachments: [{ id: 'old', storagePath: 'p/old' }] })];
      var d = _formOpen('jobs', 'j1'); d.rec.title = 'Typed'; d.returnTo = 'workspace';
      d.rec.attachments.push({ id: 'new', storagePath: 'p/new' });
      _formLeave('jobs');
      var parked = [d.state, __toasts[0].title, __dropped.length];
      __toasts[0].undo();
      var resumed = [jobSubView, jobActiveId, __renders, __views, d.returnTo, _formDraft.jobs === d];
      _formCancel('jobs');
      return [parked, resumed, __dropped, __deleted, JOBS[0].title, JOBS[0].attachments.length];
    """)
    assert out == [["parked", "form_left_unsaved JOB-101", 0], ["form", "j1", ["jobs:form:j1"], ["jobs"], "workspace", True], ["new"], ["p/new"], "Kitchen", 1]


def test_a_file_removed_in_the_job_form_is_forgotten_only_after_the_save(run):
    out = run("""
      JOBS = [job({ attachments: [{ id: 'photo', storagePath: 'p/photo' }, { id: 'plan', storagePath: 'p/plan' }] })];
      var d = _formOpen('jobs', 'j1');
      d.rec.attachments.splice(0, 1);
      var before = __forgot.length;
      var saved = _formCommit('jobs');
      return [before, __forgot, saved.attachments.map(function(a) { return a.id; })];
    """)
    assert out == [0, ["photo:p/photo"], ["plan"]]


# ── Stored files that more than one record lists ──────────────────────────────

def test_a_stored_file_is_in_use_while_any_request_quote_estimate_or_job_lists_it(run):
    out = run("""
      REQUESTS = [{ id: 'r1', overview: { images: [{ id: 'i1', storagePath: 'r/img' }] }, notes: [{ id: 'n1', files: [{ id: 'f1', storagePath: 'r/note' }] }] }];
      QUOTES = [quote({ images: [{ id: 'i1', storagePath: 'r/shared' }] })];
      ESTIMATES = [{ id: 'e1', images: [{ id: 'i9', storagePath: 'r/est' }] }];
      __inUse['r/job'] = true;
      return ['r/img', 'r/note', 'r/shared', 'r/est', 'r/job', 'r/nobody', ''].map(_storedFileInUse);
    """)
    assert out == [True, True, True, True, True, False, False]


# ── The request form (it already holds a copy) ────────────────────────────────

def test_a_request_file_taken_off_in_the_form_is_deleted_after_save_and_only_if_nothing_lists_it(run):
    out = run("""
      QUOTES = [quote({ images: [{ id: 'i1', storagePath: 'r/shared' }] })];        // the quote made from the request still lists this one
      _reqFormGone('r1').push('r/shared'); _reqFormGone('r1').push('r/own');
      var before = __apis.length;
      _reqFormSaved('r1');
      var saved = __apis.slice();
      _reqFormGone('r2').push('r/other');
      _reqFormDrop('r2');                                                           // Cancel: nothing is deleted
      _reqFormSaved('r2');
      return [before, saved, __apis.length];
    """)
    assert out == [0, ["POST /api/requests/files/delete r/own"], 1]


def test_a_note_file_picked_and_then_cancelled_does_not_wait_for_the_next_save(run):
    out = run("""
      var done = { id: 'f1', name: 'a.pdf', storagePath: 'r/a' }, going = { id: 'f2', name: 'b.pdf', uploading: true };
      _reqPendingFiles['form:r1'] = [done, going];
      _reqFormKeep = { id: 'r1' };
      _reqFormDrop('r1');
      return [__apis, _reqPendingFiles['form:r1'].map(function(f) { return f.id; }), going.dropped === true, _reqFormKeep, __pendingNotified];
    """)
    # the stored one is removed; the one still going up is marked, and removed when it lands (in the form's upload callback)
    assert out == [["POST /api/requests/files/delete r/a"], ["f2"], True, None, 1]


# ── Lists of files ────────────────────────────────────────────────────────────

def test_a_file_that_stays_keeps_the_stored_object(run):
    """The stored object is the one a finishing upload writes its link to; the draft's copy is older."""
    out = run("""
      var base = [{ id: 'a' }, { id: 'b' }], rec = [{ id: 'a' }, { id: 'c', name: 'new' }];
      var liveA = { id: 'a', url: 'https://stored/a' }, liveB = { id: 'b' }, liveD = { id: 'd', name: 'from a teammate' };
      var out = _formMergeIdList(base, rec, [liveA, liveB, liveD]);
      return [out.map(function(a) { return a.id; }), out[0] === liveA, out[2] === rec[1], out[0].url];
    """)
    assert out == [["a", "d", "c"], True, True, "https://stored/a"]      # b removed here, c added here, d arrived, a kept as stored


def test_in_a_list_with_an_old_file_a_file_listed_by_id_still_keeps_the_stored_object(run):
    out = run("""
      var legacy = { name: 'legacy', dataUrl: 'data:x' };
      var base = [legacy, { id: 'a', dataUrl: 'data:y' }], rec = [legacy, { id: 'a', dataUrl: 'data:y' }, { id: 'n', name: 'new' }];
      var liveA = { id: 'a', url: 'https://stored/a', storagePath: 'p/a' };           // its upload finished meanwhile
      var out = _formMergeIdList(base, rec, [legacy, liveA]);
      return [out.length, out[1] === liveA, out[2].id];
    """)
    assert out == [3, True, "n"]


def test_a_finished_upload_is_not_a_change_but_an_added_or_removed_file_is(run):
    out = run("""
      var base = invoice({ attachments: [{ id: 'a', dataUrl: 'data:x' }] });
      var linked = invoice({ attachments: [{ id: 'a', url: 'https://stored/a', storagePath: 'p/a' }] });
      var added = invoice({ attachments: [{ id: 'a', dataUrl: 'data:x' }, { id: 'b' }] });
      return [_formChangedKeys(base, linked, ['attachments']), _formChangedKeys(base, added, ['attachments']),
              _formChangedKeys(base, invoice({ attachments: [] }), ['attachments']), _formChangedKeys(base, invoice({ attachments: [{ id: 'a', dataUrl: 'data:x' }], subject: 'S' }), ['attachments'])];
    """)
    assert out == [[], ["attachments"], ["attachments"], ["subject"]]


def test_merging_file_lists_never_invents_an_empty_list(run):
    out = run("""
      var base = quote(), rec = quote(); delete base.images; delete rec.images;
      var live = quote(); delete live.images;
      return ['images' in _formMerge(base, rec, live, ['attachments', 'images'])];
    """)
    assert out == [False]


# ── Opening, cancelling ───────────────────────────────────────────────────────

def test_the_form_gets_a_copy_and_typing_does_not_touch_the_stored_record(run):
    out = run("""
      QUOTES = [quote()];
      var d = _formOpen('quotes', 'q1');
      d.rec.title = 'Typed'; d.rec.lineItems.push({ id: 'l2' }); d.rec.client.company = 'X';
      return [QUOTES[0].title, QUOTES[0].lineItems.length, QUOTES[0].client.company, d.rec !== QUOTES[0], _formChanged(d), __saves.length];
    """)
    assert out == ["Deck", 1, "Rivera", True, True, 0]


def test_a_redraw_gets_the_same_draft_and_a_missing_record_gets_none(run):
    out = run("""
      QUOTES = [quote()];
      var d = _formOpen('quotes', 'q1'); d.rec.title = 'Typed';
      var again = _formOpen('quotes', 'q1');
      return [again === d, again.rec.title, _formOpen('invoices', 'nope'), _formOpen('quotes', null), _formOpen('quotes', undefined)];
    """)
    assert out == [True, "Typed", None, None, None]


def test_what_the_first_draw_fills_in_is_not_a_change(run):
    out = run("""
      QUOTES = [quote()]; delete QUOTES[0].images;
      var d = _formOpen('quotes', 'q1');
      d.rec.createdAt = 'now'; d.rec.inclusions = [];           // the form's own draw does this
      var before = _formChanged(d);
      _formSettled(d);
      var settled = _formChanged(d);
      d.rec.title = 'Typed'; _formSettled(d);                   // a later redraw must not swallow a real change
      return [before, settled, _formChanged(d)];
    """)
    assert out == [True, False, True]


def test_cancel_keeps_nothing(run):
    out = run("""
      INVOICES = [invoice()];
      var d = _formOpen('invoices', 'i1');
      d.rec.status = 'paid'; d.rec.paidAt = 'x'; d.rec.lineItems[0].unitPrice = 777;
      _formCancel('invoices');
      return [INVOICES[0].status, INVOICES[0].paidAt === undefined, INVOICES[0].lineItems[0].unitPrice, _formDraft.invoices, d.state, __saves.length, __toasts.length];
    """)
    assert out == ["sent", True, 100, None, "dropped", 0, 0]


def test_cancel_drops_the_files_that_were_added_in_the_form_and_only_those(run):
    out = run("""
      INVOICES = [invoice({ attachments: [{ id: 'old', storagePath: 'p/old' }] })];
      var d = _formOpen('invoices', 'i1');
      d.rec.attachments.push({ id: 'new1', storagePath: 'p/new1' }); d.rec.attachments.push({ id: 'new2' });
      _formCancel('invoices');
      QUOTES = [quote({ attachments: [{ id: 'qold', storagePath: 'q/old' }] })];
      var q = _formOpen('quotes', 'q1');
      q.rec.attachments.push({ id: 'qnew', storagePath: 'q/new' }); q.rec.images.push({ id: 'img', storagePath: 'q/img' }); q.rec.attachments.push({ id: 'still', uploading: true });
      _formCancel('quotes');
      return [__dropped, __deleted, __apis];
    """)
    assert out == [["new1", "new2"], ["p/new1"], ["POST /api/quotes/files/delete q/new", "POST /api/quotes/files/delete q/img"]]


# ── Save ──────────────────────────────────────────────────────────────────────

def test_save_stores_the_merge_once_and_hands_back_the_stored_record(run):
    out = run("""
      QUOTES = [quote()];
      var d = _formOpen('quotes', 'q1'); d.rec.title = 'Typed';
      QUOTES[0] = quote({ clientMessage: 'teammate' });               // a refresh replaced the record meanwhile
      var saved = _formCommit('quotes');
      return [saved === QUOTES[0], saved.title, saved.clientMessage, __saves.length, __saves[0].list[0].title, _formDraft.quotes, d.state];
    """)
    assert out == [True, "Typed", "teammate", 1, "Typed", None, "saved"]


def test_a_quote_sent_from_its_form_is_marked_in_the_same_save(run):
    out = run("""
      QUOTES = [quote()];
      _formOpen('quotes', 'q1').rec.title = 'Typed';
      var saved = _formCommit('quotes', { status: 'awaiting-response', sentAt: 'T' });
      return [saved.status, saved.sentAt, saved.title, __saves.length, __saves[0].list[0].status];
    """)
    assert out == ["awaiting-response", "T", "Typed", 1, "awaiting-response"]


def test_sending_does_not_overwrite_an_answer_the_client_already_gave(run):
    """`also` as a function is given the stored record: the quote form's Send uses it."""
    out = run("""
      function sentMark(stored) { return (stored.status === 'approved' || stored.status === 'converted') ? null : { status: 'awaiting-response', sentAt: 'T' }; }
      QUOTES = [quote(), quote({ id: 'q2', quoteNum: 7 })];
      _formOpen('quotes', 'q1').rec.title = 'Typed';
      QUOTES[0] = quote({ status: 'approved', approvedAt: 'A' });       // the client approved while the form was open
      var a = _formCommit('quotes', sentMark);
      _formOpen('quotes', 'q2').rec.title = 'Typed';
      var b = _formCommit('quotes', sentMark);
      return [a.status, a.approvedAt, a.title, 'sentAt' in a, b.status, b.sentAt];
    """)
    assert out == ["approved", "A", "Typed", False, "awaiting-response", "T"]


def test_the_default_contract_text_only_fills_an_invoice_that_has_none(run):
    out = run("""
      INVOICES = [invoice({ contractNote: '' }), invoice({ id: 'i2', invoiceNum: 1043, contractNote: '' })];
      _formOpen('invoices', 'i1').rec.subject = 'Typed';
      INVOICES[0] = invoice({ contractNote: 'A teammate wrote these terms' });
      var a = _formCommit('invoices', null, { contractNote: 'Default terms' });
      _formOpen('invoices', 'i2').rec.subject = 'Typed';
      var b = _formCommit('invoices', null, { contractNote: 'Default terms' });
      return [a.contractNote, a.subject, b.contractNote];
    """)
    assert out == ["A teammate wrote these terms", "Typed", "Default terms"]


def test_without_edit_permission_nothing_is_changed_and_the_form_stays(run):
    out = run("""
      INVOICES = [invoice()];
      var d = _formOpen('invoices', 'i1'); d.rec.subject = 'Typed';
      __canEdit = false;
      var saved = _formCommit('invoices');
      return [saved, INVOICES[0].subject, __saves.length, _formDraft.invoices === d, d.state];
    """)
    assert out == [None, "Kitchen", 0, True, "open"]


def test_a_record_deleted_meanwhile_is_not_brought_back(run):
    out = run("""
      INVOICES = [invoice()];
      var d = _formOpen('invoices', 'i1'); d.rec.subject = 'Typed';
      INVOICES = [];
      var saved = _formCommit('invoices');
      return [saved, INVOICES.length, __saves.length, _formDraft.invoices, d.state, __toasts];
    """)
    assert out == [None, 0, 0, None, "dropped", ["form_record_gone {name}"]]


def test_a_removed_file_is_forgotten_only_after_the_save_and_with_its_stored_link(run):
    out = run("""
      INVOICES = [invoice({ attachments: [{ id: 'a' }, { id: 'b' }] })];
      var d = _formOpen('invoices', 'i1');
      d.rec.attachments.splice(0, 1);                                  // 'a' taken off the draft
      var beforeSave = __forgot.length;
      INVOICES[0].attachments[0].storagePath = 'p/a';                  // its upload finished meanwhile, on the stored object
      var saved = _formCommit('invoices');
      return [beforeSave, __forgot, saved.attachments.map(function(x) { return x.id; }), __saves.length];
    """)
    assert out == [0, ["a:p/a"], ["b"], 1]


def test_a_quote_file_removed_in_the_form_is_deleted_from_storage_at_save(run):
    out = run("""
      QUOTES = [quote({ attachments: [{ id: 'a', storagePath: 'q/a' }], images: [{ id: 'i', storagePath: 'q/i' }] })];
      var d = _formOpen('quotes', 'q1');
      d.rec.attachments = []; _qtFormFileOff(d, 'attachments', { id: 'a', storagePath: 'q/a' });
      var before = __apis.length;
      _formCommit('quotes');
      return [before, __apis];
    """)
    assert out == [0, ["POST /api/quotes/files/delete q/a"]]


def test_a_stored_quote_file_is_not_deleted_while_a_quote_or_a_job_still_lists_it(run):
    """A quote's files are copied onto the job it becomes, and onto its duplicate."""
    out = run("""
      var file = { id: 'a', storagePath: 'q/a' }, other = { id: 'b', storagePath: 'q/b' }, third = { id: 'c', storagePath: 'q/c' };
      QUOTES = [quote({ attachments: [file, other, third] }), quote({ id: 'q2', quoteNum: 7, attachments: [{ id: 'a2', storagePath: 'q/a' }] })];
      __inUse['q/b'] = true;                                           // a job lists this one
      var d = _formOpen('quotes', 'q1'); d.rec.attachments = [];
      _formCommit('quotes');
      return __apis;
    """)
    assert out == ["POST /api/quotes/files/delete q/c"]


def test_the_default_contract_is_written_at_save_not_when_the_box_is_ticked(run):
    out = run("""
      QUOTES = [quote({ contractNote: 'Old terms' })];
      var d = _formOpen('quotes', 'q1'); d.rec.applyContractToAll = true; d.rec.contractNote = 'New terms';
      var before = [__settingsSaves, SETTINGS.defaultContractNote];
      _formCancel('quotes');
      var afterCancel = [__settingsSaves, SETTINGS.defaultContractNote];
      d = _formOpen('quotes', 'q1'); d.rec.applyContractToAll = true; d.rec.contractNote = 'New terms';
      _formCommit('quotes');
      return [before, afterCancel, __settingsSaves, SETTINGS.defaultContractNote];
    """)
    assert out == [[0, None], [0, None], 1, "New terms"]


# ── Payments and the invoice form ─────────────────────────────────────────────

PAID = "{ status: 'paid', paidAt: '2026-11-15T12:00:00.000Z', amountPaid: 100, payment: { method: 'check', reference: '42' } }"


def test_a_payment_that_arrived_survives_a_save_that_changed_something_else(run):
    out = run("""
      INVOICES = [invoice()];
      var d = _formOpen('invoices', 'i1'); d.rec.lineItems[0].unitPrice = 333;
      INVOICES[0] = invoice(%s);
      var saved = _formCommit('invoices');
      return [saved.status, saved.paidAt, saved.payment, saved.lineItems[0].unitPrice];
    """ % PAID)
    assert out == ["paid", "2026-11-15T12:00:00.000Z", {"method": "check", "reference": "42"}, 333]


def test_a_status_picked_while_the_form_did_not_show_paid_never_undoes_a_payment(run):
    out = run("""
      INVOICES = [invoice()];
      var d = _formOpen('invoices', 'i1'); d.rec.status = 'cancelled';       // picked while the box showed Sent
      INVOICES[0] = invoice(%s);
      var saved = _formCommit('invoices');
      return [saved.status, saved.paidAt, saved.amountPaid];
    """ % PAID)
    assert out == ["paid", "2026-11-15T12:00:00.000Z", 100]


def test_leaving_paid_in_a_form_that_showed_paid_un_marks(run):
    out = run("""
      INVOICES = [invoice(%s)];
      var d = _formOpen('invoices', 'i1');
      d.rec.status = 'sent'; delete d.rec.paidAt; delete d.rec.amountPaid; delete d.rec.payment; d.chosen = true;   // what invUnmarkPaid leaves
      var saved = _formCommit('invoices');
      return [saved.status, 'paidAt' in saved, 'amountPaid' in saved, 'payment' in saved];
    """ % PAID)
    assert out == ["sent", False, False, False]


def test_an_un_mark_does_not_undo_a_payment_the_form_never_showed(run):
    """The form showed a hand payment; the person left Paid; meanwhile a processor's payment replaced it."""
    out = run("""
      INVOICES = [invoice(%s)];
      var d = _formOpen('invoices', 'i1');
      d.rec.status = 'sent'; delete d.rec.paidAt; delete d.rec.amountPaid; delete d.rec.payment; d.chosen = true;
      INVOICES[0] = invoice({ status: 'paid', paidAt: '2026-11-16T09:00:00.000Z', amountPaid: 100, payment: { method: 'stripe', reference: 'pi_1' } });
      var saved = _formCommit('invoices');
      return [saved.status, saved.paidAt, saved.payment, __toasts];
    """ % PAID)
    assert out == ["paid", "2026-11-16T09:00:00.000Z", {"method": "stripe", "reference": "pi_1"}, ["inv_form_paid_arrived {name}"]]


def test_the_person_is_told_when_a_payment_arrived_under_the_form_and_not_otherwise(run):
    out = run("""
      INVOICES = [invoice(), invoice({ id: 'i2', invoiceNum: 1043 })];
      var d = _formOpen('invoices', 'i1'); d.rec.subject = 'Typed';
      INVOICES[0] = invoice(%s);
      _formCommit('invoices');
      var told = __toasts.slice();
      var e = _formOpen('invoices', 'i2'); e.rec.subject = 'Typed';
      _formCommit('invoices');
      INVOICES[0].subject = 'x';
      var f = _formOpen('invoices', 'i1'); f.rec.subject = 'Again';          // already paid when the form opened: nothing to tell
      _formCommit('invoices');
      return [told, __toasts.length];
    """ % PAID)
    assert out == [["inv_form_paid_arrived {name}"], 1]


def test_a_payment_that_arrived_is_brought_into_the_draft_before_a_status_pick_is_read(run):
    out = run("""
      INVOICES = [invoice()];
      var d = _formOpen('invoices', 'i1'); d.rec.subject = 'Typed';
      var none = _invFormTakePayment(d);
      INVOICES[0] = invoice(%s);
      var took = _invFormTakePayment(d);
      return [none, took, d.rec.status, d.rec.paidAt, d.base.status, d.rec.subject, _formChangedKeys(d.base, d.rec, ['attachments'])];
    """ % PAID)
    # the form now shows Paid, and the payment is not counted as the person's own change
    assert out == [False, True, "paid", "2026-11-15T12:00:00.000Z", "paid", "Typed", ["subject"]]


STRIPE = "{ status: 'paid', paidAt: '2026-11-16T15:00:00.000Z', amountPaid: 100, payment: { method: 'stripe', reference: 'pi_1' } }"


def test_a_paid_set_by_hand_in_the_form_gives_way_to_the_payment_that_arrived(run):
    """The blocker of the code review: Sent, picked Paid by hand, the client pays online, picked Sent again."""
    out = run("""
      INVOICES = [invoice()];
      var d = _formOpen('invoices', 'i1');
      d.rec.status = 'paid'; d.rec.paidAt = 'by-hand'; d.rec.amountPaid = 777; d.rec.payment = { method: 'cash', reference: '' }; d.chosen = true;
      INVOICES[0] = invoice(%s);
      var took = _invFormTakePayment(d);
      return [took, d.rec.status, d.rec.paidAt, d.rec.amountPaid, d.rec.payment, d.base.paidAt, d.chosen, _formChangedKeys(d.base, d.rec, ['attachments'])];
    """ % STRIPE)
    assert out == [True, "paid", "2026-11-16T15:00:00.000Z", 100, {"method": "stripe", "reference": "pi_1"}, "2026-11-16T15:00:00.000Z", False, []]


def test_a_hand_mark_and_a_processor_payment_never_make_a_mixed_record(run):
    out = run("""
      INVOICES = [invoice()];
      var d = _formOpen('invoices', 'i1');
      d.rec.status = 'paid'; d.rec.paidAt = 'by-hand'; d.rec.amountPaid = 777; d.rec.lineItems[0].unitPrice = 777;
      INVOICES[0] = invoice(%s);
      var saved = _formCommit('invoices');
      return [saved.status, saved.paidAt, saved.amountPaid, saved.payment, saved.lineItems[0].unitPrice, __toasts];
    """ % STRIPE)
    assert out == ["paid", "2026-11-16T15:00:00.000Z", 100, {"method": "stripe", "reference": "pi_1"}, 777, ["inv_form_paid_arrived {name}"]]


def test_an_edited_paid_date_does_not_bring_half_a_payment_back(run):
    """The form showed Paid; a teammate un-marked it; the person only corrected the paid date."""
    out = run("""
      INVOICES = [invoice(%s)];
      var d = _formOpen('invoices', 'i1'); d.rec.paidAt = '2026-11-01T12:00:00.000Z';
      INVOICES[0] = invoice();
      var saved = _formCommit('invoices');
      return [saved.status, 'paidAt' in saved, 'amountPaid' in saved, 'payment' in saved];
    """ % PAID)
    assert out == ["sent", False, False, False]


def test_a_draft_that_already_left_paid_on_purpose_is_not_put_back(run):
    out = run("""
      INVOICES = [invoice(%s)];
      var d = _formOpen('invoices', 'i1'); d.rec.status = 'sent'; d.chosen = true;
      return [_invFormTakePayment(d), d.rec.status];
    """ % PAID)
    assert out == [False, "sent"]


def test_a_payment_is_taken_even_after_the_person_took_back_their_own_paid(run):
    """Marking Paid and un-marking it in the same form overrules nothing; a real payment that then arrives is still shown."""
    out = run("""
      INVOICES = [invoice()];
      var d = _formOpen('invoices', 'i1'); d.rec.status = 'cancelled';
      INVOICES[0] = invoice(%s);
      var took = _invFormTakePayment(d);
      return [took, d.rec.status, d.base.status, d.rec.paidAt];
    """ % PAID)
    assert out == [True, "paid", "paid", "2026-11-15T12:00:00.000Z"]


# ── Leaving another way ───────────────────────────────────────────────────────

def test_leaving_an_unchanged_form_says_nothing(run):
    out = run("""
      QUOTES = [quote()];
      var d = _formOpen('quotes', 'q1');
      _formLeave('quotes');
      return [_formDraft.quotes, _formParked.quotes, d.state, __toasts.length, __timers.length];
    """)
    assert out == [None, None, "dropped", 0, 0]


def test_leaving_a_changed_form_saves_nothing_and_offers_to_go_back(run):
    out = run("""
      QUOTES = [quote()];
      var d = _formOpen('quotes', 'q1'); d.rec.title = 'Typed';
      _formLeave('quotes');
      var toast = __toasts[0];
      var state = [_formDraft.quotes, _formParked.quotes === d, d.state, QUOTES[0].title, __saves.length, toast.title, toast.undoLabel, typeof toast.undo];
      toast.undo();                                                        // "Keep editing"
      return [state, _formDraft.quotes === d, d.state, _formParked.quotes, __views, quoteSubView, quoteActiveId, __renders, d.rec.title];
    """)
    assert out[0] == [None, True, "parked", "Deck", 0, "form_left_unsaved QT-6", "form_keep_editing {name}", "function"]
    assert out[1:] == [True, "open", None, ["quotes"], "form", "q1", ["quotes:form:q1"], "Typed"]


def test_keep_editing_closes_the_phone_menu_and_the_message_gets_its_phone_layout(run):
    out = run("""
      QUOTES = [quote()];
      var older = { classList: { add: function(c) { older.cls = c; } } }, newest = { classList: { add: function(c) { newest.cls = c; } } };
      __toastNodes = [older, newest];
      var d = _formOpen('quotes', 'q1'); d.rec.title = 'Typed';
      _formLeave('quotes');
      __toasts[0].undo();
      return [older.cls || null, newest.cls, __drawerClosed, __views];
    """)
    assert out == [None, "studio-toast--stack", 1, ["quotes"]]


def test_the_form_comes_back_where_the_person_was(run):
    out = run("""
      QUOTES = [quote()];
      var d = _formOpen('quotes', 'q1');
      var inner = scroller(), outer = scroller();
      _formKeepScroll(d, inner, outer);                       // first draw: stays at the top
      var first = [inner.scrollTop, outer.scrollTop];
      inner.scrollTop = 640; inner.handlers[0](); outer.scrollTop = 30; outer.onscroll();
      var inner2 = scroller(), outer2 = scroller();
      _formKeepScroll(d, inner2, outer2);                     // a redraw
      d.rec.title = 'Typed';
      _formLeave('quotes');
      inner2.scrollTop = 0; inner2.handlers[0]();             // the view was hidden: not the person scrolling
      var kept = d.scroll.slice();
      __toasts[0].undo();
      var inner3 = scroller(), outer3 = scroller();
      _formKeepScroll(d, inner3, outer3);                     // "Keep editing"
      return [first, [inner2.scrollTop, outer2.scrollTop], kept, [inner3.scrollTop, outer3.scrollTop]];
    """)
    assert out == [[0, 0], [0, 30], [640, 30], [640, 30]]


def test_keep_editing_does_nothing_for_someone_who_lost_access_to_the_section(run):
    out = run("""
      QUOTES = [quote()];
      var d = _formOpen('quotes', 'q1'); d.rec.title = 'Typed';
      _formLeave('quotes');
      __canView = false;
      __toasts[0].undo();
      return [d.state, _formDraft.quotes, _formParked.quotes, __views, __renders, __timers[0].ms];
    """)
    assert out == ["dropped", None, None, [], [], 120000]


def test_a_draft_nobody_went_back_to_is_thrown_away_with_its_files(run):
    out = run("""
      INVOICES = [invoice(), invoice({ id: 'i2', invoiceNum: 1043 })];
      var d = _formOpen('invoices', 'i1'); d.rec.attachments.push({ id: 'new', storagePath: 'p/new' });
      _formLeave('invoices');
      var parked = [d.state, __dropped.length];
      var e = _formOpen('invoices', 'i2'); e.rec.subject = 'Other';
      _formLeave('invoices');                                              // a newer one takes its place
      var first = [d.state, __dropped, __deleted];
      __timers[__timers.length - 1].fn();                                  // and the newer one runs out of time
      __toasts[0].undo();                                                  // the old message's button does nothing now
      return [parked, first, e.state, _formParked.invoices, _formDraft.invoices, __views.length];
    """)
    assert out == [["parked", 0], ["dropped", ["new"], ["p/new"]], "dropped", None, None, 0]


def test_opening_another_record_leaves_the_first_form(run):
    out = run("""
      QUOTES = [quote(), quote({ id: 'q2', quoteNum: 7 })];
      var d = _formOpen('quotes', 'q1'); d.rec.title = 'Typed';
      var e = _formOpen('quotes', 'q2');
      return [e.id, d.state, _formParked.quotes === d, __toasts.length, QUOTES[0].title];
    """)
    assert out == ["q2", "parked", True, 1, "Deck"]


# ── Quote files: uploaded when picked, listed only on the draft ───────────────

def test_a_quote_upload_that_ends_after_save_puts_its_link_on_the_stored_quote(run):
    out = run("""
      QUOTES = [quote()];
      var d = _formOpen('quotes', 'q1'), att = { id: 'f1', name: 'plan.pdf', uploading: true };
      d.rec.attachments.push(att);
      _formCommit('quotes');
      QUOTES[0] = JSON.parse(JSON.stringify(QUOTES[0]));               // a refresh replaced the stored object meanwhile
      att.url = 'https://stored/f1'; att.storagePath = 'q/f1'; delete att.uploading;
      var kept = _qtFormFileLanded(d, 'attachments', att);
      return [kept, QUOTES[0].attachments[0], __saves.length, __apis.length];
    """)
    assert out == [True, {"id": "f1", "name": "plan.pdf", "url": "https://stored/f1", "storagePath": "q/f1"}, 2, 0]


def test_a_quote_upload_that_ends_while_the_form_is_open_saves_nothing(run):
    out = run("""
      QUOTES = [quote()];
      var d = _formOpen('quotes', 'q1'), att = { id: 'f1', storagePath: 'q/f1' };
      d.rec.attachments.push(att);
      return [_qtFormFileLanded(d, 'attachments', att), __saves.length, __apis.length, QUOTES[0].attachments.length];
    """)
    assert out == [True, 0, 0, 0]


def test_a_quote_upload_that_ends_after_cancel_or_after_the_file_was_taken_off_is_deleted(run):
    out = run("""
      QUOTES = [quote()];
      var d = _formOpen('quotes', 'q1'), att = { id: 'f1', uploading: true };
      d.rec.attachments.push(att);
      _formCancel('quotes');                                           // still uploading: nothing to delete yet
      var atCancel = __apis.length;
      att.storagePath = 'q/f1';
      var a = _qtFormFileLanded(d, 'attachments', att);
      var e = _formOpen('quotes', 'q1'), att2 = { id: 'f2', uploading: true };
      e.rec.attachments.push(att2); e.rec.attachments.splice(0, 1); _qtFormFileOff(e, 'attachments', att2);   // added, then taken off
      att2.storagePath = 'q/f2';
      var b = _qtFormFileLanded(e, 'attachments', att2);
      return [atCancel, a, b, __apis, __saves.length];
    """)
    assert out == [0, False, False, ["POST /api/quotes/files/delete q/f1", "POST /api/quotes/files/delete q/f2"], 0]


def test_a_quote_upload_that_fails_after_save_comes_off_the_stored_quote(run):
    out = run("""
      QUOTES = [quote()];
      var d = _formOpen('quotes', 'q1'), att = { id: 'f1', uploading: true };
      d.rec.attachments.push(att);
      _formCommit('quotes');
      _qtFormFileFailed(d, 'attachments', att);
      return [QUOTES[0].attachments.length, __saves.length];
    """)
    assert out == [0, 2]


# ── The file outbox: a file picked in a form that was cancelled ───────────────

def test_an_abandoned_file_leaves_the_device_and_storage(run):
    out = run("""
      _obxLive.w = { ref: {}, onDone: function() {} };
      _obxAbandon({ id: 'w' });                                        // waiting: dropped
      _obxAbandon({ id: 's', storagePath: 'p/s' });                    // already stored: dropped and deleted
      var ref = { id: 'u' }; _obxSending.u = true;
      _obxAbandon(ref);                                                // going up right now: deleted when it lands
      var during = [__dropped.slice(), __deleted.slice(), 'w' in _obxLive];
      ref.storagePath = 'p/u'; _obxLive.u.onDone(true);
      var ref2 = { id: 'f' }; _obxSending.f = true; _obxMirror.f = { landedPath: 'p/f-landed' };
      _obxAbandon(ref2);
      _obxLive.f.onDone(false);                                        // that attempt failed: nothing waits to try again
      _obxMirror.h = { landedPath: 'p/h-landed' };
      _obxAbandon({ id: 'h' });                                        // its bytes landed, its link was never read
      __refs.k = [{}];
      _obxAbandon({ id: 'k', storagePath: 'p/k' });                    // a saved record lists it after all: left alone
      _obxAbandon(null); _obxAbandon({});
      return [during, __dropped, __deleted, Object.keys(_obxLive)];
    """)
    assert out == [[["w", "s"], ["p/s"], False], ["w", "s", "u", "f", "h"], ["p/s", "p/u", "p/f-landed", "p/h-landed"], []]


# ── The page: the forms stay on the draft ─────────────────────────────────────

def _form(page_text, name):
    return _fn(page_text.split("\n"), name)


def test_neither_form_saves_or_touches_the_stored_list(page_text):
    for name, lst in (("renderQuoteForm", "QUOTES"), ("renderInvForm", "INVOICES"), ("renderJobForm", "JOBS")):
        form = _form(page_text, name)
        code = "\n".join(line for line in form.split("\n") if not line.lstrip().startswith("//"))
        assert "saveQuotes(" not in code and "saveInvoices(" not in code and "saveJobs(" not in code, name         # _formCommit saves
        assert "mkQuote(" not in code and "mkInvoice(" not in code and "mkJob(" not in code, name                  # a form opens what exists
        assert not re.search(r"\b" + lst + r"\b", code), name                           # the form never reads or writes the list
        assert "saveSettings(" not in code, name                                        # nor the company's settings
        assert "apiCall(" not in code or name == "renderQuoteForm", name
        assert "/files/delete" not in code, name                                        # a stored file is deleted only by the helpers
        assert "_obxForget(" not in code, name
        assert code.rstrip().endswith("_formSettled(_d);\n}"), name
        assert "_formKeepScroll(_d, " in code, name


def test_each_form_gets_its_record_only_from_the_draft(page_text):
    quote_form, invoice_form = _form(page_text, "renderQuoteForm"), _form(page_text, "renderInvForm")
    assert "var _d = _formOpen('quotes', id);" in quote_form and "var quote = _d.rec;" in quote_form
    assert "var _d = _formOpen('invoices', editId);" in invoice_form and "var inv = _d.rec;" in invoice_form
    assert quote_form.count("_formCommit('quotes'") == 1 and invoice_form.count("_formCommit('invoices'") == 1
    assert quote_form.count("_formCancel('quotes')") == 1 and invoice_form.count("_formCancel('invoices')") == 2   # Cancel; Back and Cancel
    job_form = _form(page_text, "renderJobForm")
    assert "var _d = _formOpen('jobs', editId);" in job_form and "if (!_d) { goJobList(); return; }" in job_form and "var job = _d.rec;" in job_form
    # a NEW draft starts from a current copy of the job (not on a redraw of the same form)
    assert "if (!_formDraft.jobs || _formDraft.jobs.id !== editId) _jobFormFresh(editId);" in job_form
    assert job_form.index("_jobFormFresh(editId);") < job_form.index("var _d = _formOpen('jobs', editId);")
    assert job_form.count("_formCommit('jobs'") == 1 and job_form.count("_formCancel('jobs')") == 1          # Back and Cancel share one exit
    assert "backBtn.onclick = _exit;" in job_form and "btnCancel.onclick = _exit;" in job_form


def test_the_job_form_writes_its_draft_and_save_fills_only_blanks(page_text):
    form = _form(page_text, "renderJobForm")
    for line in ("titleInp.oninput=function(){ job.title=titleInp.value; };", "notesTa.oninput=function(){ job.internalNotes=notesTa.value; };",
                 "clientInp.oninput=function(){ job.client.company=clientInp.value; };", "spInp.oninput=function(){ job.salesperson=spInp.value; };"):
        assert line in form, line
    save = form[form.index("btnSave.onclick = function() {"):]
    # a box is written at Save only when it no longer holds what it showed (never unconditionally: that overrode a teammate)
    assert not re.search(r"^\s*job\.(title|salesperson|internalNotes) = ", save, re.M) and not re.search(r"^\s*job\.client\.\w+ = ", save, re.M)
    assert "var saved = _formCommit('jobs', null, fill);" in save and "geocodeJobAddr(saved);" in save
    # what a box only shows fills a blank the job HAD when the form opened: a value cleared on purpose is not put back
    for line in ("if (!_was.salesperson) fill.salesperson = spInp.value;", "if (!_wasClient.company) fill.client.company = clientInp.value;",
                 "if (!_wasClient.propertyAddress) fill.client.propertyAddress = addrInp.value.trim();"):
        assert line in save, line
    assert "'Job #'+_stored.jobNum" in save                    # the number the stored job has now
    assert "goJobWorkspace(saved.id);" in save and "goJobDetail(saved.id);" in save
    # where to go back to lives on the draft, so a redraw does not forget it
    assert "if (_d.fresh) _d.returnTo = _jobFormReturnTo;" in form
    # the payment plan is part of the draft; the photo's x and the badge follow the invoice form
    assert "jobPlanEditorOpen(job, refreshSplitHint, { draft: true });" in form
    assert "_obxBadgeInto(row, _formFileNow('jobs', job.id, 'attachments', att), att.id, renderJfAttList);" in form
    assert "if (gone && !_formWasThere(_d, 'attachments', gone.id)) _obxAbandon(gone);" in form
    editor = _fn(page_text.split("\n"), "jobPlanEditorOpen")
    assert "if (!(opts && opts.draft)) saveJobs();" in editor and editor.count("saveJobs()") == 1


def test_the_refresh_pill_and_the_job_form_take_a_set_aside_change_the_same_way(page_text):
    assert page_text.count("function _takePendingJob(jid) {") == 1
    assert "var pend = _takePendingJob(jid);" in page_text
    assert "_rtTakePendingJob = function(jid) {" in page_text and "var _rtTakePendingJob = null;" in page_text
    fresh = _fn(page_text.split("\n"), "_jobFormFresh")
    assert "if (!unsent && typeof _rtTakePendingJob === 'function') _rtTakePendingJob(id);" in fresh and "loadFromBackend();" in fresh


def test_the_status_pick_is_remembered_on_the_draft_and_reads_an_arrived_payment_first(page_text):
    form = _form(page_text, "renderInvForm")
    assert "var statusChosenHere = !!_d.chosen;" in form
    # leaving Paid counts only when the stored invoice had a payment to overrule, and going back to Paid stops it counting
    assert "_d.chosen = statusChosenHere && _d.base.status === 'paid';" in form
    assert "if (status === 'paid') statusChosenHere = false;" in form
    # back to Paid on an invoice that was paid: the payment it had comes back, through the one writer
    assert "if (status === 'paid' && prev !== 'paid' && _d.base.status === 'paid') { inv.status = prev; invKeepArrivedPayment(inv, _d.base, false); }" in form
    pick = form[form.index("sel.onchange=function(){"):form.index("var prev = inv[key];")]
    pick = "\n".join(line for line in pick.split("\n") if not line.lstrip().startswith("//"))       # code, not comments
    # a payment that was taken is always announced: the box counts as not having shown Paid
    assert re.search(r"if \(key === 'status' && _invFormTakePayment\(_d\)\) \{\s*shown = '';", pick)
    assert "showToast(t('inv_form_paid_arrived'))" in pick


def test_what_is_typed_in_the_invoice_text_boxes_goes_to_the_draft_and_save_reads_no_box(page_text):
    form = _form(page_text, "renderInvForm")
    for line in ("subjInp.oninput = function(){ inv.subject = subjInp.value; };", "msgTa.oninput = function(){ inv.clientMessage = msgTa.value; };",
                 "contractTa.oninput = function(){ inv.contractNote = contractTa.value; };", "notesTa.oninput = function(){ inv.internalNotes = notesTa.value; };"):
        assert line in form, line
    save = form[form.index("function doSave() {"):]
    assert "subjInp" not in save and "msgTa" not in save and "notesTa" not in save
    assert "var saved = _formCommit('invoices', null, fill);" in save
    assert "(contractTa && !inv.contractNote && contractTa.value) ? { contractNote: contractTa.value } : null" in save


def test_save_and_and_the_quote_menu_act_on_the_stored_record(page_text):
    invoice_form, quote_form = _form(page_text, "renderInvForm"), _form(page_text, "renderQuoteForm")
    assert "invSendEmail(saved);" in invoice_form and "invSendText(saved);" in invoice_form
    assert "invSendEmail(inv)" not in invoice_form and "invSendText(inv)" not in invoice_form
    assert quote_form.count("var saved=_qtFormSave();\n      if(!saved) return;") == 2 and "_qtSentMark" not in quote_form
    assert "qtSend(saved, 'text');" in quote_form and "qtSend(saved, 'email');" in quote_form and "convertQuoteToJob(saved);" in quote_form
    assert "qtSend(quote" not in quote_form and "sendQuoteEmail(" not in quote_form and "convertQuoteToJob(quote)" not in quote_form
    # the file badge and link read the stored object when there is one, not the draft's older copy
    assert "var _now = _formFileNow('invoices', inv.id, 'attachments', att);" in invoice_form and "_obxBadgeInto(row, _now, att.id, renderInvAttList);" in invoice_form


def test_the_refresh_and_the_re_send_no_longer_step_around_an_open_form(page_text):
    code = "\n".join(line for line in page_text.split("\n") if not line.lstrip().startswith("//"))
    assert "_invEditorDirty" not in code
    assert "quoteSubView !== 'form' &&" not in code
    assert "jobSubView !== 'form' &&" not in code                  # the job form's Save merges onto the job as stored now, so it must be current
    resend = _fn(page_text.split("\n"), "_resendUnsent")
    assert "=== 'form'" not in resend


def test_every_way_out_of_a_form_goes_through_the_draft(page_text):
    lines = page_text.split("\n")
    for line_start in ("function goInvList()", "function goInvForm(id)", "function goQuoteList()", "function goQuoteForm(id)"):
        line = next(l for l in lines if l.startswith(line_start))
        assert "_formLeave('" in line, line_start
    assert "_formLeave('invoices');" in _fn(lines, "goInvDetail") and "_formLeave('quotes');" in _fn(lines, "goQuoteDetail")
    switch = _fn(lines, "switchView")
    assert "_formLeave('invoices'); invSubView = 'list';" in switch and "_formLeave('quotes'); quoteSubView = 'list';" in switch
    for line_start in ("function goJobList()", "function goJobForm(id)", "function goJobDetail(id)"):
        line = next(l for l in lines if l.startswith(line_start))
        assert "_formLeave('jobs');" in line, line_start
    assert "_formLeave('jobs');" in _fn(lines, "goJobWorkspace")
    # the workspace router sets the job screen before it calls switchView: the draft tells, not the screen name
    assert "if (typeof _formDraft !== 'undefined' && _formDraft.jobs) _formLeave('jobs');" in switch
    assert "if (typeof reqSubView !== 'undefined' && reqSubView === 'form') { _reqFormDrop(reqActiveId); reqSubView = 'list'; }" in switch


def test_the_new_messages_exist_in_both_languages(page_text):
    for key, hole in (("form_left_unsaved", "{name}"), ("form_keep_editing", None), ("form_record_gone", None)):
        found = re.findall(r"\b" + key + r"\s*:\s*'([^']*)'", page_text)
        assert len(found) == 2 and found[0] != found[1], key
        if hole:
            assert all(hole in text for text in found), key
