"""

Until this run `/api/sync` stored whatever status the app sent. A copy of an invoice
loaded before a payment arrived (an open form, a background tab, a second device, a
retried save, an older backup) put it back to "sent" and dropped the paid date,
amount and method. A deliberate "mark as unpaid" sends the very same record, so the
app now names the payment it knew about in `_payBase`, and `invoice_guard.keep_payment`
decides.

These are the rule's own tests. The routes that apply it are tested in
test_routes_security.py (TestAStaleSaveNeverUndoesAPayment), and the app's half in
test_invoice_payment_base.py.
"""

import re

import pytest

from invoice_guard import BASE_KEY, NO_DATE, PAID_KEYS, keep_payment, kept_view, payment_name
from page_helpers import DASHBOARD

PAID_AT = "2026-11-14T18:00:00.000Z"
STORED = {
    "id": "inv1", "status": "paid", "total": 1200, "notes": "old note",
    "paidAt": PAID_AT, "amountPaid": 1200, "payment": {"method": "stripe", "reference": "pi_123"},
    "receiptSentAt": "2026-11-14T18:00:05Z", "receiptSentVia": "email",
}


def stale(**over):
    """The copy a device holds when it never saw the payment."""
    rec = {"id": "inv1", "status": "sent", "total": 1200, "notes": "edited on the phone"}
    rec.update(over)
    return rec


# ── The list of paid fields is the app's list ────────────────────────────────

def test_the_paid_fields_are_the_apps_paid_fields():
    page = DASHBOARD.read_text(encoding="utf-8")
    m = re.search(r"var INV_PAID_KEYS = \[([^\]]+)\]", page)
    assert m, "INV_PAID_KEYS not found in dashboard.html"
    assert tuple(re.findall(r"'([A-Za-z]+)'", m.group(1))) == PAID_KEYS


# ── A copy that did not know: the payment stays, the edit is saved ───────────

@pytest.mark.parametrize("status", ["sent", "past-due", "draft", "cancelled", "<b>anything</b>"])
def test_a_copy_that_never_saw_the_payment_cannot_undo_it(status):
    record, kept = keep_payment(STORED, stale(status=status))
    assert kept is True
    assert record["status"] == "paid"
    for key in PAID_KEYS:
        assert record[key] == STORED[key], key
    assert record["notes"] == "edited on the phone"      # the user's other edit is saved


def test_a_record_with_no_status_at_all_cannot_undo_it():
    """The typed column defaults to "draft" when the key is missing."""
    rec = stale()
    del rec["status"]
    record, kept = keep_payment(STORED, rec)
    assert kept is True and record["status"] == "paid" and record["paidAt"] == PAID_AT


@pytest.mark.parametrize("base", ["", "2026-11-01T12:00:00.000Z", "paid", None, 0, True, False, [PAID_AT], {"paidAt": PAID_AT}])
def test_naming_a_different_payment_is_not_knowing_this_one(base):
    record, kept = keep_payment(STORED, stale(**{BASE_KEY: base}))
    assert kept is True and record["status"] == "paid" and record["paidAt"] == PAID_AT


def test_stale_paid_fields_on_the_incoming_copy_are_replaced_not_mixed():
    """An older payment's leftovers on the stale copy must not survive beside the stored one."""
    stored = {"id": "inv1", "status": "paid", "paidAt": PAID_AT, "payment": {"method": "cash"}}
    rec = stale(amountPaid=5, receiptSentAt="2020-01-01", receiptSentVia="text", payment={"method": "check"})
    record, kept = keep_payment(stored, rec)
    assert kept is True
    assert record["payment"] == {"method": "cash"} and record["paidAt"] == PAID_AT
    # the stored payment has no amount and no receipt stamp: neither does the result
    assert "amountPaid" not in record and "receiptSentAt" not in record and "receiptSentVia" not in record


# ── A copy that knew: a deliberate change goes through ───────────────────────

@pytest.mark.parametrize("status", ["sent", "past-due", "cancelled", "draft"])
def test_a_deliberate_unpay_by_a_copy_that_knew_goes_through(status):
    record, kept = keep_payment(STORED, stale(status=status, **{BASE_KEY: PAID_AT}))
    assert kept is False
    assert record["status"] == status
    assert not any(k in record for k in PAID_KEYS)


def test_a_paid_invoice_with_no_date_is_named_by_the_word_paid():
    """."""
    stored = {"id": "inv1", "status": "paid", "reconciled_at": "2026-11-01"}
    assert payment_name(stored) == NO_DATE == "paid"
    assert keep_payment(stored, stale(**{BASE_KEY: "paid"}))[1] is False      # knew
    assert keep_payment(stored, stale())[1] is True                           # did not
    assert keep_payment(stored, stale(**{BASE_KEY: ""}))[1] is True           # an empty base is not "paid"


def test_a_numeric_paid_date_compares_by_its_text():
    stored = {"id": "inv1", "status": "paid", "paidAt": 1763143200000}
    assert keep_payment(stored, stale(**{BASE_KEY: "1763143200000"}))[1] is False
    assert keep_payment(stored, stale(**{BASE_KEY: 1763143200000}))[1] is False
    assert keep_payment(stored, stale(**{BASE_KEY: "1763143200001"}))[1] is True


# ── Everything else is stored as it was sent ─────────────────────────────────

@pytest.mark.parametrize("stored", [None, {}, {"id": "inv1", "status": "sent"}, {"id": "inv1", "status": "draft", "paidAt": PAID_AT}, "not a dict"])
def test_nothing_is_protected_when_the_server_holds_no_payment(stored):
    rec = stale(status="paid", paidAt="2026-11-15T12:00:00.000Z", payment={"method": "cash"})
    record, kept = keep_payment(stored, rec)
    assert kept is False and record == rec
    record, kept = keep_payment(stored, stale())
    assert kept is False and record == stale()


def test_an_edit_of_a_paid_invoice_is_stored_as_sent():
    """Date Paid, method, reference and the receipt stamps are editable on a paid invoice."""
    rec = dict(STORED, paidAt="2026-11-13T12:00:00.000Z", receiptSentVia="text", notes="thanks")
    record, kept = keep_payment(STORED, rec)
    assert kept is False and record == rec


# ── The wire field never reaches storage; inputs are never changed ───────────

@pytest.mark.parametrize("stored", [None, {}, {"status": "sent"}, STORED])
@pytest.mark.parametrize("status", ["sent", "paid"])
@pytest.mark.parametrize("base", [PAID_AT, "", "junk left by an older server"])
def test_the_wire_field_is_never_stored(stored, status, base):
    record, _ = keep_payment(stored, stale(status=status, **{BASE_KEY: base}))
    assert BASE_KEY not in record


def test_neither_input_is_modified():
    stored, rec = dict(STORED), stale(**{BASE_KEY: "x"})
    before_stored, before_rec = dict(stored), dict(rec)
    record, kept = keep_payment(stored, rec)
    assert kept is True and stored == before_stored and rec == before_rec and record is not rec


def test_a_non_dict_record_does_not_crash():
    assert keep_payment(STORED, None) == ({"status": "paid", **{k: STORED[k] for k in PAID_KEYS}}, True)


# ── What the app is told ─────────────────────────────────────────────────────

def test_the_answer_names_the_invoice_and_carries_only_the_payment():
    record, _ = keep_payment(STORED, stale())
    view = kept_view(record)
    assert view == {"id": "inv1", "status": "paid", **{k: STORED[k] for k in PAID_KEYS}}
    assert "notes" not in view and "total" not in view
    assert kept_view({"id": "x", "status": "paid", "paidAt": "", "amountPaid": None}) == {"id": "x", "status": "paid"}
