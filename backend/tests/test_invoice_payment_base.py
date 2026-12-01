"""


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

VARS = ["_SERVER_OWNED_FIELDS", "INV_PAID_KEYS", "_invInFlight"]
FUNCTIONS = ["_ownedBase", "_payName", "_payBaseFor", "_invUnseenPayment", "_invWirePayload", "_invNoteInFlight", "_invClearInFlight",
             "_invKeepServerPayment", "invKeepArrivedPayment", "_invoiceSyncShape", "_obxSendRefs", "_obxSendRef", "_obxRefDone"]

PRELUDE = """
var _carriedBase = { invoices: {} }, _syncSnapshot = { invoices: {} }, _dirtyIds = { invoices: new Set() };
var _obxMirror = {};
var INVOICES = [], LS_INV_KEY = 'ls_inv', __ls = {}, __toasts = [], __repaints = 0;
var localStorage = { setItem: function(k, v) { __ls[k] = v; } };
function _obxLsReplacer() { return undefined; }
function t(k) { return '[' + k + '] {num} {n} {list}'; }
var window = { Studio: { toast: function(o) { __toasts.push(o); } } };
function showToast(m) { __toasts.push({ title: m }); }
var invSubView = 'detail';
var document = { querySelector: function() { return { dataset: { view: 'invoices' } }; } };
function invPollRerender() { __repaints++; }
var P = '2026-11-14T18:00:00.000Z';
function synced(rec) { _syncSnapshot.invoices[rec.id] = JSON.stringify(rec); }
"""


@pytest.fixture(scope="module")
def page_text():
    return DASHBOARD.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def run(page_text):
    node = shutil.which("node")
    if not node:
        if os.environ.get("CI"):
            pytest.fail("node is required on CI: these are the only unit tests of what the app tells the server about a payment")
        pytest.skip("node not installed")
    lines = page_text.split("\n")
    source = ("\n".join(_extract(lines, n, "var") for n in VARS) + "\n"
              + "\n".join(_fn(lines, n) for n in FUNCTIONS) + "\n")

    def _run(body):
        script = PRELUDE + source + "\nconsole.log(JSON.stringify((function(){\n" + body + "\n})()));\n"
        p = subprocess.run([node, "-"], input=script, capture_output=True, text=True, timeout=60)
        assert p.returncode == 0, p.stderr[-2000:]
        return json.loads(p.stdout.strip().splitlines()[-1])
    return _run


# ── The payment this device knows the server to hold ─────────────────────────

def test_a_device_that_never_synced_a_payment_knows_none(run):
    out = run("""
      synced({ id: 'a', status: 'sent' }); synced({ id: 'b', status: 'draft', paidAt: P });   // a date without the status is not a payment
      return [_payBaseFor('a'), _payBaseFor('b'), _payBaseFor('never-synced')];
    """)
    assert out == ["", "", ""]


def test_the_base_is_the_paid_date_of_the_synced_copy(run):
    out = run("""
      synced({ id: 'a', status: 'paid', paidAt: P });
      synced({ id: 'b', status: 'paid' });                         // repaired by the reconcile tool: paid, no date
      synced({ id: 'c', status: 'paid', paidAt: 1763143200000 });
      return [_payBaseFor('a'), _payBaseFor('b'), _payBaseFor('c')];
    """)
    assert out == ["2026-11-14T18:00:00.000Z", "paid", "1763143200000"]


def test_an_edit_carried_from_an_earlier_visit_uses_the_base_it_was_made_on(run):
    """After a reload the snapshot is rebuilt from the server; the carried base is what the edit was made against."""
    out = run("""
      synced({ id: 'a', status: 'paid', paidAt: P });
      _carriedBase.invoices.a = { status: 'sent' };                // edited while it was still unpaid here
      _carriedBase.invoices.b = { status: 'paid', paidAt: P };
      return [_payBaseFor('a'), _payBaseFor('b')];
    """)
    assert out == ["", "2026-11-14T18:00:00.000Z"]


def test_a_payment_this_device_is_still_sending_counts_as_known(run):
    """Mark paid, then Undo before the first save has been answered."""
    out = run("""
      synced({ id: 'a', status: 'sent' });
      var before = _payBaseFor('a');
      var ids = _invNoteInFlight({ invoices: [{ id: 'a', status: 'paid', paidAt: P }], clients: [{ id: 'c' }] }, 7);
      var during = _payBaseFor('a');
      _invClearInFlight(ids, 7);
      return { before: before, ids: ids, during: during, after: _payBaseFor('a') };
    """)
    assert out == {"before": "", "ids": ["a"], "during": "2026-11-14T18:00:00.000Z", "after": ""}


def test_a_save_in_flight_never_takes_knowledge_away(run):
    """An un-pay still on its way (it may fail): a second save must still name the payment."""
    out = run("""
      synced({ id: 'a', status: 'paid', paidAt: P });
      _invNoteInFlight({ invoices: [{ id: 'a', status: 'sent' }] }, 1);
      return _payBaseFor('a');
    """)
    assert out == "2026-11-14T18:00:00.000Z"


def test_an_older_save_settling_does_not_clear_a_newer_ones_note(run):
    out = run("""
      var first = _invNoteInFlight({ invoices: [{ id: 'a', status: 'paid', paidAt: 'old' }] }, 1);
      var second = _invNoteInFlight({ invoices: [{ id: 'a', status: 'paid', paidAt: P }] }, 2);
      _invClearInFlight(first, 1);
      var kept = _payBaseFor('a');
      _invClearInFlight(second, 2);
      return [kept, Object.keys(_invInFlight).length];
    """)
    assert out == ["2026-11-14T18:00:00.000Z", 0]


# ── What goes on the wire ────────────────────────────────────────────────────

def test_a_deliberate_unpay_names_the_payment_and_a_stale_copy_cannot(run):
    out = run("""
      synced({ id: 'knew', status: 'paid', paidAt: P });           // this device loaded the payment, the user then un-marked it
      synced({ id: 'stale', status: 'sent' });                     // this device never saw a payment
      var payload = { invoices: [{ id: 'knew', status: 'sent', notes: 'n' }, { id: 'stale', status: 'sent', notes: 'edited' },
                                 { id: 'cancel', status: 'cancelled' }], clients: [{ id: 'c1' }] };
      synced({ id: 'cancel', status: 'paid', paidAt: P });
      var wire = _invWirePayload(payload);
      return { knew: wire.invoices[0]._payBase, stale: '_payBase' in wire.invoices[1], cancel: wire.invoices[2]._payBase,
               sameClients: wire.clients === payload.clients, notes: wire.invoices[0].notes };
    """)
    assert out == {"knew": "2026-11-14T18:00:00.000Z", "stale": False, "cancel": "2026-11-14T18:00:00.000Z", "sameClients": True, "notes": "n"}


def test_the_wire_copy_never_touches_the_record_or_the_payload(run):
    """The payload becomes the sync baseline; a `_payBase` in it would make every invoice look changed for ever."""
    out = run("""
      synced({ id: 'a', status: 'paid', paidAt: P });
      var rec = { id: 'a', status: 'sent' }, payload = { invoices: [rec] };
      var wire = _invWirePayload(payload);
      return { wireHas: wire.invoices[0]._payBase === P, recordHas: '_payBase' in rec, payloadHas: '_payBase' in payload.invoices[0],
               separate: wire !== payload && wire.invoices[0] !== rec };
    """)
    assert out == {"wireHas": True, "recordHas": False, "payloadHas": False, "separate": True}


def test_nothing_is_added_when_nothing_is_known(run):
    out = run("""
      synced({ id: 'a', status: 'sent' }); synced({ id: 'p', status: 'paid', paidAt: P });
      var payload = { invoices: [{ id: 'a', status: 'past-due' }, { id: 'p', status: 'paid', paidAt: P, notes: 'x' }, { id: 'new', status: 'draft' }] };
      var noInvoices = { jobs: [{ id: 'j' }] };
      return { same: _invWirePayload(payload) === payload, sameOther: _invWirePayload(noInvoices) === noInvoices,
               none: _invWirePayload(null) === null };
    """)
    assert out == {"same": True, "sameOther": True, "none": True}


def test_a_paid_invoice_never_carries_the_field_and_a_stored_leftover_is_not_sent_back(run):
    """During the deploy window an older server stores `_payBase` as an ordinary key."""
    out = run("""
      synced({ id: 'p', status: 'paid', paidAt: P });
      var payload = { invoices: [{ id: 'p', status: 'paid', paidAt: P, _payBase: 'leftover' }, { id: 'u', status: 'sent', _payBase: 'leftover' }] };
      var wire = _invWirePayload(payload);
      return { paid: '_payBase' in wire.invoices[0], unpaid: '_payBase' in wire.invoices[1], originalsKept: payload.invoices[0]._payBase === 'leftover' };
    """)
    assert out == {"paid": False, "unpaid": False, "originalsKept": True}


# ── The server answers that it kept a payment ────────────────────────────────

def test_the_kept_payment_goes_on_the_live_record_and_the_baseline_follows(run):
    out = run("""
      var inv = { id: 'a', invoiceNum: 1042, status: 'sent', notes: 'edited', amountPaid: 1 };
      INVOICES.push(inv, { id: 'other', status: 'sent' });
      synced({ id: 'a', invoiceNum: 1042, status: 'sent', notes: 'edited', amountPaid: 1 });      // what was just sent
      var n = _invKeepServerPayment([{ id: 'a', status: 'paid', paidAt: P, payment: { method: 'stripe', reference: 'pi_1', extra: 'x' }, receiptSentAt: 'r' },
                                     { id: 'not-on-this-device', status: 'paid', paidAt: P }, null]);
      return { n: n, same: INVOICES[0] === inv, status: inv.status, paidAt: inv.paidAt, payment: inv.payment, amount: 'amountPaid' in inv,
               receipt: inv.receiptSentAt, notes: inv.notes, other: INVOICES[1].status,
               baseline: JSON.parse(_syncSnapshot.invoices.a), clean: _syncSnapshot.invoices.a === JSON.stringify(_invoiceSyncShape(inv)),
               knows: _payBaseFor('a'), ls: Object.keys(__ls), toasts: __toasts.length, toast: __toasts[0].title, kind: __toasts[0].kind, repaints: __repaints };
    """)
    assert out["n"] == 1 and out["same"] is True
    assert out["status"] == "paid" and out["paidAt"] == "2026-11-14T18:00:00.000Z"
    assert out["payment"] == {"method": "stripe", "reference": "pi_1"}          # only what a payment record holds
    assert out["amount"] is False                                                # the server's payment has no amount: neither does the record
    assert out["receipt"] == "r" and out["notes"] == "edited" and out["other"] == "sent"
    assert out["baseline"]["status"] == "paid" and out["clean"] is True          # nothing left to send
    assert out["knows"] == "2026-11-14T18:00:00.000Z"                            # a later deliberate un-mark can name it
    assert out["ls"] == ["ls_inv"] and out["repaints"] == 1
    assert out["toasts"] == 1 and "[inv_kept_paid_one]" in out["toast"] and out["kind"] == "info"


def test_an_invoice_edited_again_meanwhile_stays_unsent_and_the_baseline_is_what_the_server_holds(run):
    out = run("""
      var inv = { id: 'a', status: 'sent', notes: 'a newer edit' };
      INVOICES.push(inv);
      synced({ id: 'a', status: 'sent', notes: 'what was sent' });
      _dirtyIds.invoices.add('a');
      _invKeepServerPayment([{ id: 'a', status: 'paid', paidAt: P, payment: { method: 'stripe' } }]);
      var base = JSON.parse(_syncSnapshot.invoices.a);
      return { status: inv.status, baseline: [base.status, base.paidAt, base.notes], stillDirty: _dirtyIds.invoices.has('a'),
               differs: _syncSnapshot.invoices.a !== JSON.stringify(_invoiceSyncShape(inv)), names: _payBaseFor('a') };
    """)
    # The server holds what was sent plus the payment, and the baseline says exactly that. The newer edit is
    # still unsent (the record differs from the baseline), and a deliberate un-mark can name the payment at once.
    assert out == {"status": "paid", "baseline": ["paid", "2026-11-14T18:00:00.000Z", "what was sent"], "stillDirty": True,
                   "differs": True, "names": "2026-11-14T18:00:00.000Z"}


def test_a_payment_marked_here_meanwhile_still_gets_a_truthful_baseline(run):
    """The record is left alone, but the baseline must not go on saying the server holds it unpaid."""
    out = run("""
      INVOICES.push({ id: 'a', status: 'paid', paidAt: 'mine', payment: { method: 'cash' } });
      synced({ id: 'a', status: 'sent' });
      var n = _invKeepServerPayment([{ id: 'a', status: 'paid', paidAt: P, payment: { method: 'stripe' } }]);
      return { n: n, record: INVOICES[0].paidAt, baseline: JSON.parse(_syncSnapshot.invoices.a).paidAt };
    """)
    assert out == {"n": 0, "record": "mine", "baseline": "2026-11-14T18:00:00.000Z"}


def test_several_kept_payments_are_one_message(run):
    out = run("""
      INVOICES.push({ id: 'a', invoiceNum: 1, status: 'sent' }, { id: 'b', invoiceNum: 2, status: 'sent' });
      var n = _invKeepServerPayment([{ id: 'a', status: 'paid', paidAt: P }, { id: 'b', status: 'paid', paidAt: P }]);
      return { n: n, toasts: __toasts.length, title: __toasts[0].title, none: _invKeepServerPayment([]) + _invKeepServerPayment(undefined) };
    """)
    assert out["n"] == 2 and out["toasts"] == 1 and "[inv_kept_paid_many]" in out["title"] and out["none"] == 0


# ── Wiring ───────────────────────────────────────────────────────────────────

def test_the_save_sends_the_wire_copy_and_commits_the_payload(page_text):
    sync = _fn(page_text.split("\n"), "bgSync")
    assert sync.count("apiCall('POST', '/api/sync', _wire)") == 2                 # the first try and the retry
    assert "apiCall('POST', '/api/sync', payload)" not in sync
    assert sync.index("_invWirePayload(payload)") < sync.index("_invNoteInFlight(payload, myVersion)")
    assert sync.count("_commitSyncSnapshot(payload, ") == 2 and "_commitSyncSnapshot(_wire" not in sync
    assert sync.count("_invKeepServerPayment(") == 2
    assert "_invClearInFlight(_flightIds, myVersion)" in sync[sync.index("} finally {"):]


def test_the_field_is_written_in_one_place_only(page_text):
    """`_payBase` on a record, in the snapshot or in the device copy would be sent back as proof later."""
    assert re.findall(r"([A-Za-z_.\]\[]+\._payBase)\s*=[^=]", page_text) == ["c._payBase"]
    assert "delete c._payBase" in page_text
    # Every mention of the field in the page's code is inside the block that builds the wire copy
    # (no x['_payBase'] = ..., no { _payBase: ... } anywhere else).
    start = page_text.index("// ── A save says which payment it knew about")
    end = page_text.index("var _bgSyncVersion = 0;", start)
    outside = page_text[:start] + page_text[end:]
    code = "\n".join(line for line in outside.split("\n") if not line.lstrip().startswith("//"))
    assert "_payBase" not in re.sub(r"_payBaseFor", "", code)


def test_the_backup_import_reports_kept_payments(page_text):
    i = page_text.index("var failed = [], keptPaid = 0;")
    block = page_text[i:i + 2200]
    assert "res.kept_paid" in block and "stg_import_kept_paid_one" in block and "stg_import_kept_paid_many" in block
    assert "keptPaid ? 7000 : 1400" in block


def test_every_new_message_exists_in_both_languages(page_text):
    for key in ("inv_kept_paid_one", "inv_kept_paid_many", "stg_import_kept_paid_one", "stg_import_kept_paid_many"):
        assert len(re.findall(r"\b" + key + r"\s*:", page_text)) == 2, key


def test_a_kept_payment_is_put_on_the_record_by_the_one_function_that_does_that(page_text):
    """test_invoice_receipt.py counts the writers of the paid status; this path must not add one."""
    body = _fn(page_text.split("\n"), "_invKeepServerPayment")
    assert "invKeepArrivedPayment(inv, k, false)" in body
    assert not re.search(r"status\s*=\s*'paid'", body)


def test_an_invoice_marked_paid_here_meanwhile_is_left_alone(run):
    out = run("""
      INVOICES.push({ id: 'a', status: 'paid', paidAt: 'mine', payment: { method: 'cash' } });
      var n = _invKeepServerPayment([{ id: 'a', status: 'paid', paidAt: P, payment: { method: 'stripe' } }]);
      return { n: n, paidAt: INVOICES[0].paidAt, toasts: __toasts.length };
    """)
    assert out == {"n": 0, "paidAt": "mine", "toasts": 0}


def test_a_reopened_device_names_nothing_for_a_payment_it_never_synced(run):
    """Finding 1. The page test is in test_sync_status_truth.py; this is the rule itself."""
    out = run("""
      var srv = { id: 'a', status: 'paid', paidAt: P };
      var neverSaw = _invUnseenPayment('a', srv, [{ id: 'a', status: 'sent' }]);                 // no base at all
      _carriedBase.invoices.a = { status: 'sent' };
      var baseUnpaid = _invUnseenPayment('a', srv, [{ id: 'a', status: 'sent' }]);
      _carriedBase.invoices.a = { status: 'paid', paidAt: 'an older payment' };
      var otherPayment = _invUnseenPayment('a', srv, [{ id: 'a', status: 'sent' }]);
      _carriedBase.invoices.a = { status: 'paid', paidAt: P };
      var knew = _invUnseenPayment('a', srv, [{ id: 'a', status: 'sent' }]);                     // a carried deliberate un-mark
      return { neverSaw: neverSaw, baseUnpaid: baseUnpaid, otherPayment: otherPayment, knew: knew,
               localPaid: _invUnseenPayment('a', srv, [{ id: 'a', status: 'paid', paidAt: 'mine' }]),
               serverUnpaid: _invUnseenPayment('a', { id: 'a', status: 'sent' }, [{ id: 'a', status: 'sent' }]),
               notHere: _invUnseenPayment('a', srv, []) };
    """)
    assert out == {"neverSaw": True, "baseUnpaid": True, "otherPayment": True, "knew": False,
                   "localPaid": False, "serverUnpaid": False, "notHere": False}


def test_the_form_only_overrules_a_payment_when_it_showed_paid(page_text):
    """Findings 2 and 3: a status picked while the form did not show Paid must never un-pay."""
    form = page_text[page_text.index("function renderInvForm("):]
    form = form[:form.index("\nfunction ", 10)]
    assert "if (prev === 'paid') statusChosenHere = true;" in form
    assert not re.search(r"^\s*statusChosenHere = true;", form, re.M)             # never unconditionally
    snap = form[form.index("var shown = sel.value;"):form.index("inv[key]=sel.value; if (onChange) onChange(sel.value, prev);")]
    assert "key === 'status' && prev === 'paid' && shown !== 'paid' && sel.value !== 'paid'" in snap
    assert "sel.value = 'paid'" in snap and "return;" in snap and "invUnmarkPaid" not in snap
    assert len(re.findall(r"\binv_form_paid_arrived\s*:", page_text)) == 2
