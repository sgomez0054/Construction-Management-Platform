"""

Before this run each of those four forms had its own uploader. They failed without a
word, kept the bytes inside the record (where the poll, a teammate's live update, a
full localStorage or a logout dropped them), retried a file the server would never
accept, and never touched the save icon.


"""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from test_auth_refresh_rules import _fn
from page_helpers import DASHBOARD as _REPO_DASHBOARD, _extract

DASHBOARD = Path(os.environ.get("CMP_DASHBOARD") or _REPO_DASHBOARD)

VARS = ["_OBX_SURF", "_OBX_REC_RULE", "_OBX_RULES", "_OBX_EXT_MIME", "_JOB_BACKEND_STATUS", "_SYNC_AREA_KEY",
        "_SYNC_MAX_BYTES", "_tooLargeIds", "_tooLargeTold", "_obxMirror", "_obxMem", "_obxLive", "_obxSending",
        "_obxDraining", "_dirtyIds", "_refusedIds", "_failedSyncSticky", "_pendingSync"]
FUNCTIONS = ["_obxUid", "_obxMime", "_obxPickRefusal", "_obxClassify", "_obxFacts", "_obxFindRef", "_obxRefDone",
             "_obxCounts", "_obxState", "_obxLsReplacer", "_obxBlob", "_obxAttempt", "_obxApply", "_obxSend",
             "_obxDrain", "_obxAdoptAll", "_obxHydrateAll", "_obxDetach", "_obxLocked", "_unsavedSummary",
             "_obxSafeId", "_obxRecBody", "_obxEachRecRef", "_obxRefsById", "_obxSendRef", "_obxSendRefs", "_obxSaveColl",
             "_obxPathInUse", "_obxDeleteStored", "_obxForget", "_obxGraftWaiting", "_jobSyncShape", "_invoiceSyncShape",
             "_groupSyncShape", "_syncBytes", "_syncRecordLabel", "_tooLargeLabels", "_syncSplitBySize", "_taskSig"]

PRELUDE = """
var API_URL = 'http://api';
var CURRENT_USER = { user_id: 'uid-1', access_token: 'tok' };
var navigator = { onLine: true };
var _obxLoadStarted = true, _obxFails = 0, _obxNextAt = 0, _syncLastAnswer = true;
var _settingsUnsent = false, _bgSyncPending = null, _resendRunning = false;
var __saves = [], __toasts = [], __dropped = [], __settles = [], __stored = {};
var JOBS = [{ id: 'j1', attachments: [], projectDocs: [{ id: 'd1', files: [] }], punchItems: [{ id: 'p1', attachments: [] }] }];
var EXPENSES = [{ id: 'e1', files: [] }];
var INVOICES = [{ id: 'i1', status: 'sent', attachments: [] }];
var GROUPS = [{ id: 'g1', tasks: [{ id: 't1', fileList: [] }] }, { id: 'g2', tasks: [] }];
var LS_INV_KEY = 'ls_inv', LS_KEY = 'ls_groups', __ls = {}, __queued = [], __deleted = [];
var localStorage = { setItem: function(k, v) { __ls[k] = v; } };
function bgSyncDebounced(p) { __queued.push(Object.keys(p).join(',')); }
function saveData(o) { __saves.push('board' + (o && o.soon ? ':soon' : '')); }
var _obxLoaded = true;
function _canAccess() { return true; }
function apiCall(method, path, body) { __deleted.push(path + ' ' + (body && body.storage_path)); return Promise.resolve({ ok: true }); }
function t(k) { return '[' + k + ']'; }
function saveJobs() { __saves.push('jobs'); }
function saveExpenses() { __saves.push('expenses'); }
function _syncFailToast(m) { __toasts.push(m); }
function _syncPillSettle(o) { __settles.push(o || {}); }
function _obxWhy(r) { return r; }
function _obxPaint() {}
function _obxSaveFacts() {}
function _obxLoad(cb) { cb && cb(); }
function _obxBytes(id, cb) { cb(__stored[id] || _obxMem[id] || null); }
function _obxDrop(id) { __dropped.push(id); delete _obxMirror[id]; delete _obxMem[id]; delete _obxLive[id]; }
function _obxEnqueue(o) { _obxMirror[o.fileId] = { uid: 'uid-1', surface: o.surface, recordId: o.recordId, parentId: o.parentId || '', fileId: o.fileId, state: 'waiting', at: 1, keepInline: !!o.keepInline }; __stored[o.fileId] = o.dataUrl; return _obxMirror[o.fileId]; }
function Blob(parts, o) { this.size = typeof parts[0] === 'string' ? Buffer.byteLength(parts[0]) : parts[0].length; this.type = o && o.type; }
var atob = function(s) { return Buffer.from(s, 'base64').toString('binary'); };
// A scripted server. __api: queue of { status, data, text } for our API; __put: queue for the storage PUT.
var __api = [], __put = [], __calls = [];
async function _apiStatus(method, path, body) {
  __calls.push({ path: path, body: body });
  var r = __api.length ? __api.shift() : { status: 200, data: {} };
  return { ok: r.status >= 200 && r.status < 300, status: r.status, data: r.data || null, text: r.text || '' };
}
function _obxPutBytes(url, blob, mime) { __calls.push({ put: url, mime: mime }); return Promise.resolve(__put.length ? __put.shift() : { status: 200, text: '' }); }
var DU = 'data:image/jpeg;base64,/9j/4AAQ';
function __row(surface, fileId, parentId, recordId) {
  var m = { key: 'uid-1|' + fileId, uid: 'uid-1', surface: surface, recordId: recordId || (surface === 'receipt' ? 'e1' : 'j1'), parentId: parentId || '',
            fileId: fileId, name: 'a.jpg', mime: 'image/jpeg', size: 9, state: 'waiting', reason: '', tries: 0, at: 1, landedPath: '', durable: true };
  _obxMirror[fileId] = m; __stored[fileId] = DU; return m;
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
            pytest.fail("node is required on CI: these are the only unit tests of the file outbox rules")
        pytest.skip("node not installed")
    lines = page_text.split("\n")
    source = ("\n".join(_extract(lines, n, "var") for n in VARS) + "\n"
              + "\n".join(_fn(lines, n) for n in FUNCTIONS) + "\n")

    def _run(body):
        script = (PRELUDE + source + "\n(async function(){\n" + body
                  + "\n})().then(function(r) { console.log(JSON.stringify(r)); process.exit(0); },"
                  + " function(e) { console.error(e && e.stack || e); process.exit(3); });\n")
        p = subprocess.run([node, "-"], input=script, capture_output=True, text=True, timeout=60)
        assert p.returncode == 0, p.stderr[-2000:]
        return json.loads(p.stdout.strip().splitlines()[-1])
    return _run


# ── Source guards ────────────────────────────────────────────────────────────

def test_the_four_old_uploaders_are_gone(page_text):
    """A second upload path is how a photo went up twice and a failure stayed silent."""
    assert not re.search(r"_upload(Photo|ExpenseReceipt|ProjectDocFile|PunchFile)ToStorage", page_text)


def test_no_stale_uploading_flag_is_written_by_the_four_forms(page_text):
    """`uploading: true` was saved with the record and never cleared after a reload."""
    for header in ("function _dmodOpenDetail(", "function _dmodOpenFullEditor(", "function wsRenderPunchList(", "function wsRenderPhotos("):
        start = page_text.find(header)
        assert start >= 0, header
        end = page_text.find("\nfunction ", start + 10)
        assert not re.search(r"uploading:\s*true", page_text[start:end]), header


def test_every_new_label_exists_in_both_languages(page_text):
    keys = set(re.findall(r"\b(obx_[a-z_]+|unsaved_warn_files_(?:one|many))\s*:", page_text))
    assert len(keys) >= 20
    for k in keys:
        assert len(re.findall(r"\b" + k + r"\s*:", page_text)) == 2, k


# ── What an answer from the server means ─────────────────────────────────────

@pytest.mark.parametrize("stage,status,text,kind,reason", [
    ("api", 200, "", "ok", None),
    ("put", 200, "", "ok", None),
    ("put", 400, '{"error":"Duplicate","message":"The resource already exists"}', "ok", None),
    ("put", 409, "Duplicate", "ok", None),
    ("api", 0, "", "transient", None),          # offline, timeout
    ("api", 401, "", "transient", None),        # login being refreshed
    ("api", 404, "", "transient", None),        # mid-deploy
    ("api", 429, "", "transient", None),
    ("api", 500, "", "transient", None),
    ("api", 503, "", "transient", None),
    ("put", 0, "", "transient", None),
    ("put", 403, "signature expired", "transient", None),   # the signed link ran out: ask for a new one
    ("api", 402, "", "refused", "plan"),
    ("api", 403, "", "refused", "permission"),
    ("api", 413, "", "refused", "size"),
    ("api", 422, "mime_type 'x' not allowed", "refused", "type"),
    ("api", 422, "photo_id must be alphanumeric", "refused", "other"),
    ("put", 400, '{"statusCode":"413","error":"Payload too large","message":"The object exceeded the maximum allowed size"}', "refused", "size"),
    ("put", 400, '{"statusCode":"415","error":"invalid_mime_type"}', "refused", "type"),
    ("put", 400, "something else", "refused", "other"),
])
def test_classify(run, stage, status, text, kind, reason):
    out = run(f"return _obxClassify({json.dumps(stage)}, {status}, {json.dumps(text)});")
    assert out["kind"] == kind
    assert out.get("reason") == reason


@pytest.mark.parametrize("surface,name,mime,size,want", [
    ("projdoc", "plan.pdf", "application/pdf", 10, ""),
    ("projdoc", "budget.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", 10, "type"),
    ("projdoc", "notes.txt", "text/plain", 10, "type"),
    ("projdoc", "letter.docx", "", 10, ""),                       # a phone that reports no type: go by the name
    ("projdoc", "plan.pdf", "application/pdf", 51 * 1024 * 1024, "size"),
    ("punch", "crack.jpg", "image/jpeg", 10 * 1024 * 1024, ""),
    ("punch", "crack.jpg", "image/jpeg", 10 * 1024 * 1024 + 1, "size"),
    ("punch", "spec.docx", "application/msword", 10, "type"),
    ("punch", "CRACK.JPG", "application/octet-stream", 10, ""),
    ("receipt", "IMG_1.HEIC", "", 10, ""),
    ("receipt", "scan.tiff", "image/tiff", 10, "type"),
    ("receipt", "noext", "", 10, "type"),
])
def test_a_file_the_server_would_refuse_is_refused_when_picked(run, surface, name, mime, size, want):
    out = run(f"return _obxPickRefusal({json.dumps(surface)}, _obxMime({json.dumps(name)}, {json.dumps(mime)}), {size});")
    assert out == want


def test_the_pick_rules_match_the_server_allowlists():
    """The picker must refuse exactly what backend/models.py refuses, or a file waits forever."""
    models = (Path(__file__).resolve().parents[1] / "models.py").read_text(encoding="utf-8")
    page = DASHBOARD.read_text(encoding="utf-8")

    def server(name):
        block = models[models.index(name + " = {"):]
        return set(re.findall(r'"([a-z]+/[a-z0-9.+-]+)"', block[:block.index("}")]))

    rules = page[page.index("var _OBX_RULES = {"):]
    rules = rules[:rules.index("\n};")]
    for surface, const in (("projdoc", "_PROJDOC_ALLOWED_MIME"), ("punch", "_PUNCH_ALLOWED_MIME"), ("receipt", "_RECEIPT_ALLOWED_MIME")):
        line = rules[rules.index(surface + ":"):]
        mine = set(re.findall(r"'([a-z]+/[a-z0-9.+-]+)'", line[:line.index("}")]))
        assert mine == server(const), surface


# ── The save icon's count ────────────────────────────────────────────────────

def test_a_waiting_file_on_a_saved_record_is_counted(run):
    out = run("""
      JOBS[0].attachments.push({ id: 'f1' }); __row('photo', 'f1');
      JOBS[0].projectDocs[0].files.push({ id: 'f2' }); __row('projdoc', 'f2', 'd1');
      JOBS[0].punchItems[0].attachments.push({ file_id: 'f3' }); __row('punch', 'f3', 'p1').state = 'refused';
      EXPENSES[0].files.push({ id: 'f4' }); __row('receipt', 'f4');
      var u = _unsavedSummary();
      return { files: u.files, refused: u.filesRefused, filesAny: u.filesAny, any: u.any };
    """)
    assert out == {"files": 3, "refused": 1, "filesAny": True, "any": False}


def test_not_counted_when_uploaded_never_saved_deleted_or_another_account(run):
    out = run("""
      JOBS[0].attachments.push({ id: 'done', url: 'https://x', storagePath: 'p' }); __row('photo', 'done');
      __row('receipt', 'draft', '', 'EXP-never-saved');
      __row('photo', 'gone', '', 'job-deleted');
      JOBS[0].attachments.push({ id: 'theirs' }); __row('photo', 'theirs').uid = 'uid-2';
      var u = _unsavedSummary();
      return { files: u.files, filesAny: u.filesAny };
    """)
    assert out == {"files": 0, "filesAny": False}


def test_records_unsaved_still_reads_as_before_with_no_files(run):
    out = run("var u = _unsavedSummary(); return { any: u.any, filesAny: u.filesAny, files: u.files };")
    assert out == {"any": False, "filesAny": False, "files": 0}


# ── One attempt ──────────────────────────────────────────────────────────────

def test_success_puts_the_link_on_the_live_record_and_saves(run):
    out = run("""
      JOBS[0].punchItems[0].attachments.push({ file_id: 'f1', dataUrl: DU, uploading: true });
      var m = __row('punch', 'f1', 'p1');
      __api = [{ status: 200, data: { upload_url: 'http://s/up', storage_path: 'user-1/punch/f1' } }, { status: 200, data: { url: 'https://dl/f1' } }];
      var r = await _obxSend('f1');
      var a = JOBS[0].punchItems[0].attachments[0];
      return { r: r, url: a.url, path: a.storagePath, bytes: 'dataUrl' in a, flag: 'uploading' in a, saves: __saves, dropped: __dropped,
               body: __calls[0].body, saved: __settles[__settles.length - 1].saved === true };
    """)
    assert out["r"] == "ok" and out["url"] == "https://dl/f1" and out["path"] == "user-1/punch/f1"
    assert out["bytes"] is False and out["flag"] is False
    assert out["saves"] == ["jobs"] and out["dropped"] == ["f1"] and out["saved"] is True
    assert out["body"] == {"job_id": "j1", "item_id": "p1", "file_id": "f1", "file_name": "a.jpg", "mime_type": "image/jpeg"}


def test_the_record_was_replaced_meanwhile_the_new_object_gets_the_link(run):
    """The poll and live updates replace record objects; a closure would write to a dead one."""
    out = run("""
      var old = { id: 'f1', dataUrl: DU };
      EXPENSES[0].files.push(old); __row('receipt', 'f1');
      _obxLive.f1 = { ref: old, onDone: null };
      EXPENSES = [{ id: 'e1', files: [{ id: 'f1' }] }];     // what a refresh from the server does
      __api = [{ status: 200, data: { upload_url: 'http://s/up', storage_path: 'p' } }, { status: 200, data: { url: 'https://dl' } }];
      await _obxSend('f1');
      return { live: EXPENSES[0].files[0].url, old: old.url, saves: __saves };
    """)
    assert out == {"live": "https://dl", "old": "https://dl", "saves": ["expenses"]}


def test_already_there_finishes_without_a_second_upload(run):
    out = run("""
      JOBS[0].attachments.push({ id: 'f1' }); __row('photo', 'f1');
      __api = [{ status: 200, data: { exists: true, storage_path: 'p' } }, { status: 200, data: { url: 'https://dl' } }];
      var r = await _obxSend('f1');
      return { r: r, puts: __calls.filter(function(c) { return c.put; }).length, url: JOBS[0].attachments[0].url };
    """)
    assert out == {"r": "ok", "puts": 0, "url": "https://dl"}


def test_landed_but_no_link_yet_then_only_the_link_is_asked_for(run):
    out = run("""
      JOBS[0].attachments.push({ id: 'f1' }); var m = __row('photo', 'f1');
      __api = [{ status: 200, data: { upload_url: 'http://s/up', storage_path: 'p' } }, { status: 500 }];
      var r1 = await _obxSend('f1');
      var landed = m.landedPath, stillThere = !!_obxMirror.f1;
      __calls = []; __api = [{ status: 200, data: { url: 'https://dl' } }];
      var r2 = await _obxSend('f1');
      return { r1: r1, landed: landed, stillThere: stillThere, r2: r2, second: __calls.map(function(c) { return c.path || 'PUT'; }), url: JOBS[0].attachments[0].url };
    """)
    assert out == {"r1": "transient", "landed": "p", "stillThere": True, "r2": "ok",
                   "second": ["/api/jobs/photos/download-url"], "url": "https://dl"}


def test_a_refusal_is_kept_named_and_not_sent_again_by_a_drain(run):
    out = run("""
      JOBS[0].projectDocs[0].files.push({ id: 'f1', dataUrl: DU }); var m = __row('projdoc', 'f1', 'd1');
      __api = [{ status: 422, text: "mime_type 'x' not allowed" }];
      var r = await _obxSend('f1');
      var n1 = __calls.length, st1 = m.state, why1 = m.reason;
      _obxDrain({ now: true }); await new Promise(function(res) { setTimeout(res, 20); });
      var n2 = __calls.length;
      __api = [{ status: 200, data: { upload_url: 'u', storage_path: 'p' } }, { status: 200, data: { url: 'https://dl' } }];
      _obxDrain({ now: true, force: true }); await new Promise(function(res) { setTimeout(res, 20); });
      return { r: r, state: st1, reason: why1, kept: JOBS[0].projectDocs[0].files.length, toast: __toasts.length, n1: n1, n2: n2,
               afterTap: JOBS[0].projectDocs[0].files[0].url };
    """)
    assert out["r"] == "refused" and out["state"] == "refused" and out["reason"] == "type"
    assert out["kept"] == 1 and out["toast"] == 1
    assert out["n1"] == 1 and out["n2"] == 1, "a refused file was sent again without being asked"
    assert out["afterTap"] == "https://dl"


def test_offline_nothing_is_sent_and_the_file_stays(run):
    out = run("""
      JOBS[0].attachments.push({ id: 'f1' }); __row('photo', 'f1');
      navigator.onLine = false;
      var r = await _obxSend('f1');
      return { r: r, calls: __calls.length, kept: !!_obxMirror.f1 };
    """)
    assert out == {"r": "transient", "calls": 0, "kept": True}


def test_one_attempt_per_file_at_a_time(run):
    out = run("""
      JOBS[0].attachments.push({ id: 'f1' }); __row('photo', 'f1');
      __api = [{ status: 200, data: { upload_url: 'u', storage_path: 'p' } }, { status: 200, data: { url: 'https://dl' } }];
      var both = await Promise.all([_obxSend('f1'), _obxSend('f1')]);
      return { both: both.sort(), puts: __calls.filter(function(c) { return c.put; }).length };
    """)
    assert out == {"both": ["ok", "skip"], "puts": 1}


def test_another_accounts_file_is_never_sent(run):
    out = run("""
      JOBS[0].attachments.push({ id: 'f1' }); __row('photo', 'f1').uid = 'uid-2';
      var r = await _obxSend('f1');
      _obxDrain({ now: true, force: true }); await new Promise(function(res) { setTimeout(res, 20); });
      return { r: r, calls: __calls.length };
    """)
    assert out == {"r": "skip", "calls": 0}


def test_kept_on_disk_but_gone_now_means_another_tab_dealt_with_it(run):
    """Never a second upload of a receipt another tab already landed (that route replaces the stored copy)."""
    out = run("""
      EXPENSES[0].files.push({ id: 'f1' }); __row('receipt', 'f1'); delete __stored.f1;
      var r = await _obxSend('f1');
      return { r: r, calls: __calls.length, dropped: __dropped, toasts: __toasts.length };
    """)
    assert out == {"r": "skip", "calls": 0, "dropped": ["f1"], "toasts": 0}


def test_never_kept_and_gone_says_so_instead_of_retrying(run):
    out = run("""
      JOBS[0].attachments.push({ id: 'f1' }); var m = __row('photo', 'f1'); m.durable = false; delete __stored.f1;
      var r = await _obxSend('f1');
      return { r: r, reason: m.reason, calls: __calls.length };
    """)
    assert out == {"r": "refused", "reason": "gone", "calls": 0}


def test_another_tab_is_sending_it_this_tab_stands_back(run):
    out = run("""
      EXPENSES[0].files.push({ id: 'f1' }); __row('receipt', 'f1');
      Object.defineProperty(navigator, 'locks', { configurable: true, value: { request: function(name, o, fn) { return Promise.resolve(fn(null)); } } });   // the lock is held elsewhere
      var r = await _obxSend('f1');
      return { r: r, calls: __calls.length, kept: !!_obxMirror.f1, name: true };
    """)
    assert out == {"r": "skip", "calls": 0, "kept": True, "name": True}


def test_removed_in_a_form_then_cancelled_still_uploads(run):
    """Remove (x) in the expense form, then Cancel: the saved expense still lists the receipt."""
    out = run("""
      EXPENSES[0].files.push({ id: 'f1' }); __row('receipt', 'f1'); _obxLive.f1 = { ref: { id: 'f1' } };
      _obxDetach('f1');
      var counted = _unsavedSummary().files;
      __api = [{ status: 200, data: { upload_url: 'u', storage_path: 'p' } }, { status: 200, data: { url: 'https://dl' } }];
      _obxDrain({ now: true }); await new Promise(function(res) { setTimeout(res, 20); });
      return { counted: counted, url: EXPENSES[0].files[0].url };
    """)
    assert out == {"counted": 1, "url": "https://dl"}


def test_removed_in_a_form_then_saved_without_it_is_cleared_and_never_sent(run):
    out = run("""
      __row('receipt', 'f1'); _obxLive.f1 = { ref: { id: 'f1' } };      // on no saved expense
      _obxDetach('f1');
      _obxDrain({ now: true }); await new Promise(function(res) { setTimeout(res, 20); });
      return { dropped: __dropped, calls: __calls.length };
    """)
    assert out == {"dropped": ["f1"], "calls": 0}


def test_a_link_that_keeps_failing_falls_back_to_uploading_again(run):
    out = run("""
      JOBS[0].attachments.push({ id: 'f1' }); var m = __row('photo', 'f1'); m.landedPath = 'p';
      __api = [{ status: 500 }, { status: 500 }, { status: 500 }];
      await _obxSend('f1'); var after1 = m.landedPath;
      await _obxSend('f1'); await _obxSend('f1');
      return { after1: after1, after3: m.landedPath };
    """)
    assert out == {"after1": "p", "after3": ""}


def test_after_a_reload_waiting_bytes_are_put_back_in_memory_for_every_reader(run):
    """."""
    out = run("""
      EXPENSES[0].files.push({ id: 'f1' }, { id: 'up', url: 'https://x' });
      __row('receipt', 'f1'); __row('receipt', 'up');
      JOBS[0].attachments.push({ id: 'ph' }); __row('photo', 'ph');
      _obxHydrateAll(); await new Promise(function(res) { setTimeout(res, 10); });
      return { waiting: EXPENSES[0].files[0].dataUrl === DU, uploaded: 'dataUrl' in EXPENSES[0].files[1], photo: 'dataUrl' in JOBS[0].attachments[0] };
    """)
    assert out == {"waiting": True, "uploaded": False, "photo": False}


def test_an_old_file_the_server_never_takes_is_left_alone_and_not_counted(run):
    """An .xlsx on a project document from an older version must not hold the save icon red for good."""
    out = run("""
      JOBS[0].projectDocs[0].files.push({ id: 'x', name: 'budget.xlsx', type: 'application/vnd.ms-excel', dataUrl: 'data:application/vnd.ms-excel;base64,AAAA' });
      JOBS[0].punchItems[0].attachments.push({ file_id: 'w', name: 'spec.docx', mime: 'application/msword', dataUrl: 'data:application/msword;base64,AAAA' });
      var n = _obxAdoptAll(), u = _unsavedSummary();
      return { n: n, files: u.files, kept: !!JOBS[0].projectDocs[0].files[0].dataUrl, label: _obxState(JOBS[0].projectDocs[0].files[0], 'x') };
    """)
    assert out == {"n": 0, "files": 0, "kept": True, "label": "local"}


def test_a_dead_connection_stops_the_queue_and_backs_off(run):
    out = run("""
      for (var i = 0; i < 6; i++) { JOBS[0].attachments.push({ id: 'f' + i }); __row('photo', 'f' + i).at = i; }
      __api = [{ status: 0 }, { status: 0 }, { status: 0 }, { status: 0 }, { status: 0 }, { status: 0 }];
      _obxDrain({ now: true }); await new Promise(function(res) { setTimeout(res, 30); });
      var first = __calls.length, wait = _obxNextAt > Date.now();
      _obxDrain({}); await new Promise(function(res) { setTimeout(res, 20); });
      return { first: first, wait: wait, afterTimerDrain: __calls.length, kept: Object.keys(_obxMirror).length };
    """)
    assert 1 <= out["first"] <= 2 and out["wait"] is True
    assert out["afterTimerDrain"] == out["first"] and out["kept"] == 6


# ── Bytes stay out of the saved copies ───────────────────────────────────────

def test_the_device_copy_of_a_record_leaves_out_bytes_the_outbox_holds(run):
    out = run("""
      __row('projdoc', 'f1', 'd1'); __row('punch', 'f2', 'p1').durable = false;
      var rec = [{ id: 'j1', projectDocs: [{ id: 'd1', files: [{ id: 'f1', dataUrl: DU, name: 'a' }] }],
                   punchItems: [{ id: 'p1', attachments: [{ file_id: 'f2', dataUrl: DU }] }],
                   attachments: [{ id: 'other', dataUrl: DU }] }];
      var s = JSON.parse(JSON.stringify(rec, _obxLsReplacer()));
      return { held: 'dataUrl' in s[0].projectDocs[0].files[0], notHeld: 'dataUrl' in s[0].punchItems[0].attachments[0],
               unrelated: 'dataUrl' in s[0].attachments[0], name: s[0].projectDocs[0].files[0].name };
    """)
    # Dropped only when the outbox has it on disk; anything else keeps its bytes.
    assert out == {"held": False, "notHeld": True, "unrelated": True, "name": "a"}


def test_no_replacer_when_nothing_is_waiting(run):
    assert run("return _obxLsReplacer() === undefined;") is True


def test_files_an_older_version_left_in_records_are_adopted_once(run):
    out = run("""
      JOBS[0].projectDocs[0].files.push({ id: 'a', dataUrl: DU, uploading: true }, { id: 'done', dataUrl: DU, url: 'https://x' });
      JOBS[0].punchItems[0].attachments.push({ file_id: 'b', dataUrl: DU });
      EXPENSES[0].files.push({ id: 'c', dataUrl: DU }, { id: 'nobytes' });
      var n1 = _obxAdoptAll(), n2 = _obxAdoptAll();
      return { n1: n1, n2: n2, ids: Object.keys(_obxMirror).sort(), surfaces: ['a', 'b', 'c'].map(function(k) { return _obxMirror[k].surface + ':' + _obxMirror[k].parentId; }),
               keep: ['a', 'b', 'c'].map(function(k) { return _obxMirror[k].keepInline; }) };
    """)
    assert out == {"n1": 3, "n2": 0, "ids": ["a", "b", "c"], "surfaces": ["projdoc:d1", "punch:p1", "receipt:"], "keep": [False, False, False]}


def test_state_shown_beside_a_file(run):
    out = run("""
      __row('photo', 'w'); __row('photo', 'r').state = 'refused'; __row('photo', 's'); _obxSending.s = true;
      return [_obxState({ url: 'u' }, 'w'), _obxState({}, 'w'), _obxState({}, 'r'), _obxState({}, 's'),
              _obxState({}, 'nowhere'), _obxState({ dataUrl: DU }, 'legacy'), _obxState({ dataUrl: DU }, 'legacy', 'photo')];
    """)
    # A file left inside a record that the outbox did not take reads "on this device only".
    assert out == ["", "waiting", "refused", "sending", "elsewhere", "local", "elsewhere"]


def test_record_attachment_rules_match_the_server():
    models = (Path(__file__).resolve().parents[1] / "models.py").read_text(encoding="utf-8")
    page = DASHBOARD.read_text(encoding="utf-8")
    block = models[models.index("_RECORD_FILE_ALLOWED_MIME = {"):]
    server = set(re.findall(r'"([a-z]+/[a-z0-9.+-]+)"', block[:block.index("}")]))
    rule = page[page.index("var _OBX_REC_RULE = {"):]
    mine = set(re.findall(r"'([a-z]+/[a-z0-9.+-]+)'", rule[:rule.index("};")]))
    assert mine == server and "text/csv" in mine and "application/vnd.ms-excel" in mine
    # Every type the three older pickers offer is one the server takes: nothing a user
    # can pick is refused later.
    allowed = page[page.index("var FILE_ALLOWED_TYPES"):]
    offered = set(re.findall(r"'([a-z]+/[a-z0-9.+-]+)':true", allowed[:allowed.index("};")]))
    assert offered and offered <= server
    # ...and one the storage bucket takes (supabase/rls.sql is applied by hand, so the
    # live bucket is read back before a ship; this keeps the file itself in step).
    sql = (Path(__file__).resolve().parents[2] / "supabase" / "rls.sql").read_text(encoding="utf-8")
    bucket = sql[sql.index("'project-doc-files',"):]
    bucket = set(re.findall(r"'([a-z]+/[a-z0-9.+-]+)'", bucket[:bucket.index("ON CONFLICT")]))
    assert server <= bucket, sorted(server - bucket)


def test_each_new_surface_asks_the_record_file_route(run):
    out = run("""
      var m = { recordId: 'INV 22/a', parentId: 't.1', fileId: 'f1', name: 'Plan.xlsx' };
      return ['dailylog', 'jobatt', 'invatt', 'taskfile'].map(function(s) {
        return [_OBX_SURF[s].base, _OBX_SURF[s].coll, _OBX_SURF[s].body(m, 'text/csv')];
      });
    """)
    bodies = {row[2]["kind"]: row for row in out}
    assert {row[0] for row in out} == {"/api/attachments/files"}
    assert [row[1] for row in out] == ["jobs", "jobs", "invoices", "groups"]
    # ids are made safe for the server's id rule; a task file is filed under its task
    assert bodies["invoice"][2] == {"kind": "invoice", "record_id": "INV_22_a", "file_id": "f1", "file_name": "Plan.xlsx", "mime_type": "text/csv"}
    assert bodies["task"][2]["record_id"] == "t_1" and bodies["job"][2]["record_id"] == "INV_22_a"


def test_a_file_is_found_wherever_a_saved_record_lists_it(run):
    out = run("""
      JOBS[0].dailyLogs = [{ id: 'lg1', attachments: [{ id: 'dl1' }] }];
      JOBS[0].attachments.push({ id: 'ja1' });
      INVOICES[0].attachments.push({ id: 'ia1' }, { id: 'ja1' });          // the job's file copied onto its invoice
      GROUPS[1].tasks.push({ id: 't9', fileList: [{ id: 'tf1' }] });       // the task moved to another list since
      __row('dailylog', 'dl1', 'lg1'); __row('jobatt', 'ja1'); __row('invatt', 'ia1', '', 'i1'); __row('taskfile', 'tf1', 't9', 'g1');
      __row('invatt', 'gone', '', 'i1');
      return { dl: _obxFindRef(_obxMirror.dl1) === JOBS[0].dailyLogs[0].attachments[0],
               ja: _obxFindRef(_obxMirror.ja1) === JOBS[0].attachments[0],
               ia: _obxFindRef(_obxMirror.ia1) === INVOICES[0].attachments[0],
               tf: _obxFindRef(_obxMirror.tf1) === GROUPS[1].tasks[0].fileList[0],
               gone: _obxFindRef(_obxMirror.gone), counted: _obxCounts().waiting };
    """)
    assert out == {"dl": True, "ja": True, "ia": True, "tf": True, "gone": None, "counted": 4}


def test_an_uploaded_file_gets_its_link_on_every_record_that_lists_it(run):
    """A job invoiced before its file finished uploading: the invoice copy must not stay linkless."""
    out = run("""
      JOBS[0].attachments.push({ id: 'ja1', dataUrl: DU });
      INVOICES[0].attachments.push({ id: 'ja1', dataUrl: DU });            // a separate object after a reload
      __row('jobatt', 'ja1');
      __api = [{ status: 200, data: { upload_url: 'http://s/up', storage_path: 'user-1/record-files/job/j1/ja1/a.jpg' } }, { status: 200, data: { url: 'https://dl/ja1' } }];
      var r = await _obxSend('ja1');
      var j = JOBS[0].attachments[0], i = INVOICES[0].attachments[0];
      return { r: r, job: [j.url, 'dataUrl' in j], inv: [i.url, i.storagePath, 'dataUrl' in i], saves: __saves, queued: __queued, ls: Object.keys(__ls) };
    """)
    assert out["r"] == "ok" and out["job"] == ["https://dl/ja1", False]
    assert out["inv"] == ["https://dl/ja1", "user-1/record-files/job/j1/ja1/a.jpg", False]
    assert out["saves"] == ["jobs"] and out["queued"] == ["invoices"] and out["ls"] == ["ls_inv"]


def test_a_board_file_saves_the_board_through_its_own_save(run):
    """saveData stamps the task as changed; without the stamp the server keeps a teammate's older copy and drops the link."""
    out = run("""
      GROUPS[0].tasks[0].fileList.push({ id: 'tf1', dataUrl: DU });
      __row('taskfile', 'tf1', 't1', 'g1');
      __api = [{ status: 200, data: { exists: true, storage_path: 'p/record-files/task/t1/tf1/a.jpg' } }, { status: 200, data: { url: 'https://dl/tf1' } }];
      var r = await _obxSend('tf1');
      return { r: r, url: GROUPS[0].tasks[0].fileList[0].url, queued: __queued, saves: __saves, puts: __calls.filter(function(c) { return c.put; }).length };
    """)
    assert out == {"r": "ok", "url": "https://dl/tf1", "queued": [], "saves": ["board:soon"], "puts": 0}


def test_sync_shapes_strip_bytes_without_touching_the_live_record(run):
    out = run("""
      ['a', 'b', 'c'].forEach(function(id) { __row('invatt', id, '', 'i1'); });
      var job = { id: 'j1', status: 'upcoming', dailyLogs: [{ id: 'lg', attachments: [{ id: 'a', dataUrl: DU, name: 'p.jpg' }] }, { id: 'lg2' }] };
      var inv = { id: 'i1', total: 5, attachments: [{ id: 'b', dataUrl: DU }] };
      var grp = { id: 'g1', name: 'L', tasks: [{ id: 't1', fileList: [{ id: 'c', dataUrl: DU }] }, { id: 't2' }] };
      var sj = _jobSyncShape(job), si = _invoiceSyncShape(inv), sg = _groupSyncShape(grp);
      var clean = { id: 'i2', attachments: [{ id: 'z', url: 'u' }] }, cleanG = { id: 'g2', tasks: [{ id: 't', fileList: [] }] };
      return { job: JSON.stringify(sj).indexOf('base64') < 0 && sj.dailyLogs[0].attachments[0].name === 'p.jpg',
               inv: JSON.stringify(si).indexOf('base64') < 0 && si.total === 5,
               grp: JSON.stringify(sg).indexOf('base64') < 0 && sg.tasks.length === 2 && sg.name === 'L',
               live: !!(job.dailyLogs[0].attachments[0].dataUrl && inv.attachments[0].dataUrl && grp.tasks[0].fileList[0].dataUrl),
               identity: _invoiceSyncShape(clean) === clean && _groupSyncShape(cleanG) === cleanG };
    """)
    assert out == {"job": True, "inv": True, "grp": True, "live": True, "identity": True}


def test_the_device_copy_keeps_old_bytes_until_they_upload(run):
    out = run("""
      __row('invatt', 'new1', '', 'i1'); __row('invatt', 'old1', '', 'i1').keepInline = true;
      var s = JSON.parse(JSON.stringify([{ id: 'i1', attachments: [{ id: 'new1', dataUrl: DU }, { id: 'old1', dataUrl: DU }] }], _obxLsReplacer()));
      return s[0].attachments.map(function(a) { return 'dataUrl' in a; });
    """)
    assert out == [False, True]


def test_old_bytes_inside_records_are_adopted_and_marked(run):
    out = run("""
      JOBS[0].attachments.push({ id: 'ja', name: 'q.csv', type: 'text/csv', dataUrl: 'data:text/csv;base64,YQ==' }, { id: 'ph', type: 'image/jpeg', data: DU });
      JOBS[0].dailyLogs = [{ id: 'lg1', attachments: [{ id: 'dl', type: 'image/png', dataUrl: DU }] }];
      INVOICES[0].attachments.push({ id: 'ia', name: 'c.pdf', type: 'application/pdf', dataUrl: DU }, { id: 'ja', dataUrl: DU }, { id: 'up', url: 'u', dataUrl: DU });
      GROUPS[0].tasks[0].fileList.push({ id: 'tf', name: 's.xlsx', type: 'application/vnd.ms-excel', dataUrl: DU }, { id: 'bad', name: 'x.exe', type: 'application/x-msdownload', dataUrl: DU });
      var n1 = _obxAdoptAll(), n2 = _obxAdoptAll();
      var ids = Object.keys(_obxMirror).sort();
      return { n1: n1, n2: n2, ids: ids, rows: ids.map(function(k) { var m = _obxMirror[k]; return m.surface + ':' + m.recordId + ':' + m.parentId + ':' + m.keepInline; }) };
    """)
    # A photo's own bytes (`data`) belong to the Photos surface; a type the server never takes is left alone.
    assert out["n1"] == 4 and out["n2"] == 0 and out["ids"] == ["dl", "ia", "ja", "tf"]
    assert out["rows"] == ["dailylog:j1:lg1:true", "invatt:i1::true", "jobatt:j1::true", "taskfile:g1:t1:true"]


def test_a_paid_invoice_keeps_the_files_still_waiting_on_it(run):
    out = run("""
      __row('invatt', 'w1', '', 'i1');
      var local = { id: 'i1', status: 'sent', attachments: [{ id: 'srv' }, { id: 'w1', dataUrl: DU }, { id: 'up', url: 'u' }, { id: 'stale', dataUrl: DU }] };
      var server = { id: 'i1', status: 'paid', paidAt: 'x', attachments: [{ id: 'srv' }] };
      var carried = _obxGraftWaiting(local, server);
      return { carried: carried, status: server.status, ids: server.attachments.map(function(a) { return a.id; }),
               nothing: _obxGraftWaiting({ attachments: [{ id: 'srv' }] }, { attachments: [{ id: 'srv' }] }), none: _obxGraftWaiting({}, {}) };
    """)
    # Waiting (w1) and uploaded-but-unsaved (up) are carried; bytes the outbox never took are not.
    assert out == {"carried": True, "status": "paid", "ids": ["srv", "w1", "up"], "nothing": False, "none": False}


def test_a_payload_that_fits_goes_out_as_it_is(run):
    out = run("""
      var p = { invoices: [{ id: 'i1', n: 1 }], settings: { a: 1 } };
      var parts = _syncSplitBySize(p);
      return { same: parts.length === 1 && parts[0] === p, toasts: __toasts.length };
    """)
    assert out == {"same": True, "toasts": 0}


def test_a_record_too_large_to_save_is_left_out_and_named_once(run):
    out = run("""
      var big = 'x'.repeat(520000), mid = 'y'.repeat(200000);
      _dirtyIds.invoices.add('big'); _dirtyIds.jobs.add('j1');
      var p = { invoices: [{ id: 'a', pad: mid }, { id: 'big', invoiceNum: 1042, pad: big }, { id: 'b', pad: mid }],
                jobs: [{ id: 'j1', title: 'Roof', pad: mid }, { id: 'j2', pad: mid }], settings: { k: 1 } };
      var quiet0 = _syncSplitBySize(p, true), quietToasts = __toasts.length;      // a background re-send found it first: no toast
      var parts = _syncSplitBySize(p), again = _syncSplitBySize(p), quietP = _syncSplitBySize({ quotes: [{ id: 'q', pad: big }] }, true);
      var sizes = parts.map(function(x) { return Buffer.byteLength(JSON.stringify(x)); });
      var sent = []; parts.forEach(function(x) { Object.keys(x).forEach(function(k) { if (Array.isArray(x[k])) x[k].forEach(function(r) { sent.push(r.id); }); }); });
      var labels = _tooLargeLabels();
      // it shrank (its files finished uploading): it goes out and the mark clears
      var after = _syncSplitBySize({ invoices: [{ id: 'big', pad: 'small' }] });
      return { n: parts.length, maxSize: Math.max.apply(null, sizes), sent: sent.sort(), settings: parts.filter(function(x) { return x.settings; }).length,
               toasts: __toasts, quietToasts: quietToasts, labels: labels, quiet: quietP.length, afterSame: after.length === 1, labelsAfter: _tooLargeLabels() };
    """)
    assert out["n"] >= 2 and out["maxSize"] <= 512 * 1024 - 1024
    assert out["sent"] == ["a", "b", "j1", "j2"] and out["settings"] == 1
    # Named once, on a save the user made (even if a background re-send met it first), not on every save.
    assert out["quietToasts"] == 0 and len(out["toasts"]) == 1 and "[sync_too_large]" in out["toasts"][0]
    assert out["labels"] == ["[nav_invoices] “#1042”"] and out["quiet"] == 0
    assert out["afterSame"] is True and out["labelsAfter"] == []


def test_non_ascii_text_is_measured_in_bytes(run):
    """The server counts bytes. 300,000 accented letters are 600,000 bytes."""
    out = run("""
      var parts = _syncSplitBySize({ clients: [{ id: 'c1', name: 'José', notes: 'ñ'.repeat(300000) }] });
      return { parts: parts.length, labels: _tooLargeLabels().length === 0 };
    """)
    assert out["parts"] == 0


def test_too_large_is_wired_into_the_save_and_the_icon(page_text):
    sync = _fn(page_text.split("\n"), "bgSync")
    split = sync.index("_syncSplitBySize(payload")
    assert split < sync.index("apiCall('POST', '/api/sync'")           # decided before anything is posted
    assert "_part: true" in sync                                        # a piece is never split again (no loop)
    pill = _fn(page_text.split("\n"), "_syncPillSettle")
    assert "_tooLargeLabels()" in pill and "sync_tip_too_large" in pill
    for key in ("sync_too_large", "sync_tip_too_large", "obx_no_copy_here"):
        assert len(re.findall(r"\b" + key + r"\s*:", page_text)) == 2, key


def test_a_job_invoiced_in_the_same_visit_shares_one_object_and_the_invoice_is_still_saved(run):
    """B1: conversion copies the list with .slice(), so job and invoice hold the SAME reference object."""
    out = run("""
      var shared = { id: 'ja1', dataUrl: DU };
      JOBS[0].attachments.push(shared); INVOICES[0].attachments = JOBS[0].attachments.slice();
      __row('jobatt', 'ja1');
      __api = [{ status: 200, data: { upload_url: 'http://s/up', storage_path: 'p/record-files/job/j1/ja1/a.jpg' } }, { status: 200, data: { url: 'https://dl/ja1' } }];
      await _obxSend('ja1');
      return { url: INVOICES[0].attachments[0].url, saves: __saves, queued: __queued };
    """)
    assert out == {"url": "https://dl/ja1", "saves": ["jobs"], "queued": ["invoices"]}


def test_a_waiting_file_is_not_a_change_to_its_board_task(run):
    """S1: the stamp compared live bytes with the stripped synced copy, so every save re-stamped the task."""
    out = run("""
      __row('taskfile', 'tf1', 't1', 'g1');
      var live = { id: 't1', name: 'Order tile', _mt: 5, fileList: [{ id: 'tf1', name: 'a.jpg', dataUrl: DU }] };
      var synced = { id: 't1', name: 'Order tile', _mt: 1, fileList: [{ id: 'tf1', name: 'a.jpg' }] };
      var same = _taskSig(live) === _taskSig(synced);
      live.fileList[0].url = 'https://dl'; delete live.fileList[0].dataUrl;
      return { same: same, changedOnceUploaded: _taskSig(live) !== _taskSig(synced), liveKept: Array.isArray(live.fileList) };
    """)
    assert out == {"same": True, "changedOnceUploaded": True, "liveKept": True}


def test_before_the_outbox_is_read_every_file_the_server_lacks_is_carried(run):
    """S2: carried edits settle on the first load, which does not wait for the outbox list."""
    out = run("""
      _obxLoaded = false;
      var server = { id: 'i1', status: 'paid', attachments: [{ id: 'srv' }] };
      var carried = _obxGraftWaiting({ id: 'i1', attachments: [{ id: 'srv' }, { id: 'maybe-waiting' }] }, server);
      return { carried: carried, ids: server.attachments.map(function(a) { return a.id; }) };
    """)
    assert out == {"carried": True, "ids": ["srv", "maybe-waiting"]}


def test_a_piece_of_a_split_save_keeps_the_generations_of_that_save(page_text):
    """S3: a second delta pass took fresh generations for older content and marked a newer edit as saved."""
    sync = _fn(page_text.split("\n"), "bgSync")
    assert "(opts && opts._part) ? payload : _deltaSyncPayload(payload)" in sync
    assert "Object.defineProperty(p, '_gens', { value: payload._gens, enumerable: false })" in sync
    assert sync.index("defineProperty(p, '_gens'") < sync.index("_part: true })")
