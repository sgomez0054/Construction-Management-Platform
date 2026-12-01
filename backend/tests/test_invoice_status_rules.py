"""

"""

import json
import os
import re
import shutil
import subprocess

import pytest

from page_helpers import DASHBOARD, _extract

VARS = ["INV_PAID_KEYS", "INV_PAY_METHODS", "INV_PAY_PROCESSORS"]
FUNCTIONS = [
    "crwLocalDate", "invSubtotal", "invTaxAmount", "invCalcTotal",
    "invPayNoonIso", "invCleanPayment", "invPaidOnline", "invPaidSnapshot", "invPaidRestore",
    "invMarkPaid", "invUnmarkPaid", "invMarkSent", "invKeepArrivedPayment",
]

# invUnmarkPaid reads these; they are not what is under test here.
STUBS = """
function invIsOverdue() { return false; }
"""


@pytest.fixture(scope="module")
def page_text():
    return DASHBOARD.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def run(page_text):
    node = shutil.which("node")
    if not node:
        if os.environ.get("CI"):
            pytest.fail("node is required on CI: these are the only tests of the invoice send rules")
        pytest.skip("node not installed")
    lines = page_text.split("\n")
    source = (STUBS + "\n".join(_extract(lines, n, "var") for n in VARS) + "\n"
              + "\n".join(_extract(lines, n, "function") for n in FUNCTIONS))
    # A western zone on purpose: on a UTC runner a paid date stored as a bare
    # day, or sliced from a UTC instant, cannot land on the wrong day.
    env = dict(os.environ, TZ="America/Los_Angeles")

    def _run(body):
        script = source + "\nvar __r = (function(){\n" + body + "\n})();\nconsole.log(JSON.stringify(__r));\n"
        p = subprocess.run([node, "-"], input=script, capture_output=True, text=True, timeout=60, env=env)
        assert p.returncode == 0, p.stderr[-2000:]
        return json.loads(p.stdout.strip().splitlines()[-1])
    return _run


def _inv(status, **kw):
    d = {"id": "i1", "status": status, "lineItems": [{"qty": 1, "unitPrice": 1000}], "tax": 0, "discount": 0}
    d.update(kw)
    return d


PAID = dict(paidAt="2026-10-15T12:00:00.000Z", amountPaid=1000, dateSent="2026-10-02")


def _send(run, inv):
    return run(f"var i = {json.dumps(inv)}; invMarkSent(i); return {{ i: i, today: crwLocalDate() }};")


# ── sending never un-pays ─────────────────────────────────────────────────────

def test_sending_a_paid_invoice_leaves_it_paid(run):
    r = _send(run, _inv("paid", **PAID))
    assert r["i"]["status"] == "paid"
    assert r["i"]["paidAt"] == PAID["paidAt"]
    assert r["i"]["amountPaid"] == 1000
    assert r["i"]["dateSent"] == "2026-10-02"


@pytest.mark.parametrize("status", ["cancelled", "past-due", "sent"])
def test_only_a_draft_changes_status(run, status):
    r = _send(run, _inv(status, dateSent="2026-10-02"))
    assert r["i"]["status"] == status


def test_a_draft_goes_out_today(run):
    r = _send(run, _inv("draft", dateSent=""))
    assert r["i"]["status"] == "sent"
    assert r["i"]["dateSent"] == r["today"]


def test_a_draft_that_went_back_gets_the_new_date(run):
    r = _send(run, _inv("draft", dateSent="2026-01-01"))
    assert r["i"]["status"] == "sent"
    assert r["i"]["dateSent"] == r["today"]


# ── a resend keeps the date installments bill from ────────────────────────────

@pytest.mark.parametrize("status", ["sent", "past-due", "paid", "cancelled"])
def test_a_resend_keeps_the_first_send_date(run, status):
    r = _send(run, _inv(status, dateSent="2026-10-02", installment={"index": 1, "of": 3}))
    assert r["i"]["dateSent"] == "2026-10-02"


def test_an_open_invoice_with_no_date_gets_one_without_changing_status(run):
    r = _send(run, _inv("sent", dateSent=""))
    assert r["i"]["status"] == "sent"
    assert r["i"]["dateSent"] == r["today"]


def test_mark_paid_then_send_then_unmark_is_clean(run):
    r = run(f"""
      var i = {json.dumps(_inv("sent", dateSent="2026-10-02"))};
      invMarkPaid(i); invMarkSent(i); var mid = i.status;
      invUnmarkPaid(i);
      return {{ mid: mid, status: i.status, hasPaidAt: 'paidAt' in i, hasAmount: 'amountPaid' in i }};
    """)
    assert r == {"mid": "paid", "status": "sent", "hasPaidAt": False, "hasAmount": False}


# ── a payment that lands while the form is open ───────────────────────────────

def _arrive(run, edited, current, chosen=False):
    return run(f"""
      var e = {json.dumps(edited)}, c = {json.dumps(current)};
      invKeepArrivedPayment(e, c, {json.dumps(chosen)});
      return e;
    """)


def test_payment_that_arrived_survives_the_save(run):
    r = _arrive(run, _inv("sent", subject="edited"), _inv("paid", **PAID))
    assert r["status"] == "paid"
    assert r["paidAt"] == PAID["paidAt"]
    assert r["amountPaid"] == 1000
    assert r["subject"] == "edited"


def test_a_deliberate_status_pick_wins(run):
    r = _arrive(run, _inv("cancelled"), _inv("paid", **PAID), chosen=True)
    assert r["status"] == "cancelled"
    assert "paidAt" not in r


def test_nothing_happens_when_no_payment_arrived(run):
    assert _arrive(run, _inv("sent"), _inv("sent"))["status"] == "sent"
    assert _arrive(run, _inv("draft"), _inv("past-due"))["status"] == "draft"


def test_a_paid_form_copy_is_left_alone(run):
    r = _arrive(run, _inv("paid", paidAt="2026-09-01T12:00:00.000Z", amountPaid=900), _inv("paid", **PAID))
    assert r["paidAt"] == "2026-09-01T12:00:00.000Z"
    assert r["amountPaid"] == 900


def test_a_legacy_paid_row_leaves_no_empty_fields(run):
    """Older rows and webhook payments can be paid without amountPaid or paidAt."""
    r = _arrive(run, _inv("sent", paidAt="stale", amountPaid=1), _inv("paid"))
    assert r["status"] == "paid"
    assert "paidAt" not in r
    assert "amountPaid" not in r


def test_the_same_object_is_a_no_op(run):
    r = run(f"""
      var e = {json.dumps(_inv("sent"))};
      invKeepArrivedPayment(e, e, false);
      return e.status;
    """)
    assert r == "sent"


def test_no_current_record_is_a_no_op(run):
    r = run(f"""
      var e = {json.dumps(_inv("sent"))};
      invKeepArrivedPayment(e, undefined, false);
      return e.status;
    """)
    assert r == "sent"


# ── how it was paid (2026-11-10: a receipt for every paid invoice) ───────────

def _pay(run, inv, pay):
    return run(f"var i = {json.dumps(inv)}; invMarkPaid(i, {json.dumps(pay)}); return {{ i: i, day: crwLocalDate(new Date(i.paidAt)) }};")


def test_record_payment_stores_the_day_method_and_reference(run):
    r = _pay(run, _inv("sent"), {"date": "2026-12-30", "method": "check", "reference": "  Check   2231 "})
    i = r["i"]
    assert i["status"] == "paid" and i["amountPaid"] == 1000
    assert i["payment"] == {"method": "check", "reference": "Check 2231"}
    assert re.fullmatch(r"2026-12-30T\d\d:00:00\.000Z", i["paidAt"]), "a full instant, never a bare date"
    assert r["day"] == "2026-12-30", "the chosen day, in the user's own zone"
    assert i["paidAt"][:10] == "2026-12-30", "and the same day for code that slices the UTC text"


def test_no_details_is_still_a_payment(run):
    i = _pay(run, _inv("sent"), {"date": "2026-11-03", "method": "", "reference": ""})["i"]
    assert i["status"] == "paid" and "payment" not in i


@pytest.mark.parametrize("method", ["venmo", "<script>", "STRIPE", None, 7])
def test_only_listed_methods_are_stored(run, method):
    i = _pay(run, _inv("sent"), {"date": "2026-11-03", "method": method, "reference": ""})["i"]
    assert "payment" not in i


def test_a_reference_is_capped(run):
    i = _pay(run, _inv("sent"), {"method": "other", "reference": "x" * 500})["i"]
    assert len(i["payment"]["reference"]) == 80


def test_a_bad_date_falls_back_to_now_not_to_a_broken_value(run):
    i = _pay(run, _inv("sent"), {"date": "12/30/2026", "method": "cash"})["i"]
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT[\d:.]+Z", i["paidAt"])


def test_the_old_one_argument_call_is_unchanged(run):
    r = run(f"var i = {json.dumps(_inv('sent'))}; invMarkPaid(i); return i;")
    assert r["status"] == "paid" and r["amountPaid"] == 1000 and r["paidAt"] and "payment" not in r


def test_editing_details_replaces_them_and_can_clear_them(run):
    paid = _inv("paid", **PAID, payment={"method": "cash", "reference": "A"})
    assert _pay(run, paid, {"date": "2026-10-20", "method": "zelle", "reference": ""})["i"]["payment"] == {"method": "zelle", "reference": ""}
    assert "payment" not in _pay(run, paid, {"date": "2026-10-20", "method": "", "reference": ""})["i"]


def test_an_online_payment_keeps_what_the_processor_recorded(run):
    """The dialog can be open when a webhook lands. The processor's method,
    reference and amount stand; a hand-typed method must not replace them."""
    online = _inv("paid", paidAt="2026-10-15T18:22:01.123456", amountPaid=987.65,
                  payment={"method": "stripe", "reference": "pi_1"})
    i = _pay(run, online, {"method": "cash", "reference": "nope"})["i"]
    assert i["payment"] == {"method": "stripe", "reference": "pi_1"}
    assert i["amountPaid"] == 987.65


def test_unmark_clears_everything_a_payment_added(run):
    paid = _inv("paid", **PAID, payment={"method": "check", "reference": "9"},
                receiptSentAt="2026-10-16T00:00:00.000Z", receiptSentVia="email")
    r = run(f"var i = {json.dumps(paid)}; invUnmarkPaid(i); return i;")
    assert r["status"] == "sent" and r["dateSent"] == "2026-10-02"
    for k in ("paidAt", "amountPaid", "payment", "receiptSentAt", "receiptSentVia"):
        assert k not in r


def test_a_payment_that_arrived_brings_its_details(run):
    cur = _inv("paid", **PAID, payment={"method": "stripe", "reference": "pi_9"}, receiptSentAt="2026-10-16T00:00:00.000Z",
               receiptSentVia="email")
    r = _arrive(run, _inv("sent", subject="edited", payment={"method": "cash", "reference": "stale"}), cur)
    assert r["payment"] == {"method": "stripe", "reference": "pi_9"}
    assert r["receiptSentVia"] == "email" and r["subject"] == "edited"
    assert "payment" not in _arrive(run, _inv("sent", payment={"method": "cash", "reference": "stale"}), _inv("paid", **PAID))


def test_undo_puts_back_exactly_what_was_there(run):
    r = run(f"""
      var i = {json.dumps(_inv("past-due", dateSent="2026-10-02"))};
      var before = invPaidSnapshot(i);
      invMarkPaid(i, {{ date: '2026-11-01', method: 'cash', reference: 'r' }});
      i.receiptSentAt = 'x'; i.receiptSentVia = 'text';
      invPaidRestore(i, before);
      return i;
    """)
    assert r["status"] == "past-due" and r["dateSent"] == "2026-10-02"
    for k in ("paidAt", "amountPaid", "payment", "receiptSentAt", "receiptSentVia"):
        assert k not in r


def test_a_receipt_send_never_goes_through_the_invoice_sent_rule(page_text):
    """invMarkSent stamps dateSent, which installments bill from. Sending a
    receipt is recorded on receiptSentAt / receiptSentVia instead."""
    lines = page_text.split("\n")
    for name in ("invEmailReceipt", "invTextReceipt", "invOpenReceipt", "invPrintReceipt", "_invRcStampSent", "invAskPayment"):
        body = _extract(lines, name, "function")
        assert "invMarkSent" not in body and "dateSent" not in body, name


# ── the bug's shape cannot quietly come back ──────────────────────────────────

def test_nothing_forces_an_invoice_to_sent_outside_the_helpers(page_text):
    """invUnmarkPaid and invMarkSent are the only places allowed to write it."""
    hits = re.findall(r"(?<![\w.])inv\.status\s*=\s*['\"]sent['\"]", page_text)
    assert len(hits) == 2, f"expected 2 writes (invUnmarkPaid, invMarkSent), found {len(hits)}"
    lines = page_text.split("\n")
    inside = "\n".join(_extract(lines, n, "function") for n in ("invUnmarkPaid", "invMarkSent"))
    assert len(re.findall(r"(?<![\w.])inv\.status\s*=\s*['\"]sent['\"]", inside)) == 2
