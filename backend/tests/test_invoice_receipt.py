"""

A receipt is a view of the paid invoice. These tests pull the REAL builder out
of dashboard.html and run it in node, as test_invoice_status_rules.py does, so
what is tested is what the app shows, prints and texts.
"""

import json
import os
import re
import shutil
import subprocess

import pytest

from page_helpers import DASHBOARD, _extract

VARS = ["MSG_I18N", "INV_PAID_KEYS", "INV_PAY_METHODS", "INV_PAY_PROCESSORS"]
FUNCTIONS = [
    "escHtml", "mt", "fmtMoney", "crwLocalDate", "figYmd", "_figRealYmd",
    "invSubtotal", "invCalcTotal", "invCleanPayment",
    "invReceiptFacts", "invReceiptLongDate", "invReceiptHtml", "invReceiptDoc", "invReceiptText",
]
CO = {"name": "Acme Builders", "phone": "555-0100", "email": "office@acme.example", "address": "1 Main St", "logo": ""}
XSS = "<script>alert(1)</script>\"'><img src=x onerror=1>"


@pytest.fixture(scope="module")
def page_text():
    return DASHBOARD.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def run(page_text):
    node = shutil.which("node")
    if not node:
        if os.environ.get("CI"):
            pytest.fail("node is required on CI: these are the only tests of the receipt document")
        pytest.skip("node not installed")
    lines = page_text.split("\n")
    source = ("\n".join(_extract(lines, n, "var") for n in VARS) + "\n"
              + "\n".join(_extract(lines, n, "function") for n in FUNCTIONS))
    env = dict(os.environ, TZ="America/Los_Angeles")

    def _run(body):
        script = source + "\nvar __r = (function(){\n" + body + "\n})();\nconsole.log(JSON.stringify(__r));\n"
        p = subprocess.run([node, "-"], input=script, capture_output=True, text=True, timeout=60, env=env)
        assert p.returncode == 0, p.stderr[-2000:]
        return json.loads(p.stdout.strip().splitlines()[-1])
    return _run


def _inv(**kw):
    d = {"id": "i1", "invoiceNum": "1042", "status": "paid", "issuedDate": "2026-10-01",
         "paidAt": "2026-11-03T20:00:00.000Z", "amountPaid": 1000,
         "payment": {"method": "check", "reference": "Check 2231"},
         "client": {"name": "Dana Roe", "company": "Roe LLC"},
         "lineItems": [{"name": "Deck repair", "qty": 1, "unitPrice": 1000}], "tax": 0, "discount": 0}
    d.update(kw)
    return d


def _html(run, inv, lang="en", co=None):
    return run(f"return invReceiptHtml({json.dumps(inv)}, {json.dumps(lang)}, {json.dumps(co or CO)});")


def test_it_says_what_a_receipt_must_say(run):
    h = _html(run, _inv())
    for want in ("Receipt for Invoice #1042", "Acme Builders", "Roe LLC", "Amount received", "$1,000.00",
                 "November 3, 2026", "Check", "Check 2231", "Invoice total", "Balance on this invoice", "$0.00", "Deck repair"):
        assert want in h, want
    assert "Reference" in h and "Transaction ID" not in h


def test_an_installment_says_which_payment_it_is(run):
    h = _html(run, _inv(installment={"index": 2, "of": 4, "pct": 25}))
    assert "Payment 2 of 4" in h
    assert "Payment 2 of 4" not in _html(run, _inv())
    assert "Payment plan" not in _html(run, _inv(installment={"index": 5, "of": 4})), "a nonsense plan prints nothing"


def test_no_method_prints_no_method_line_and_never_a_guess(run):
    inv = _inv()
    del inv["payment"]
    h = _html(run, inv)
    assert "Payment method" not in h and "PayPal" not in h and "Reference" not in h


def test_an_online_payment_shows_a_transaction_id(run):
    h = _html(run, _inv(payment={"method": "stripe", "reference": "pi_3"}, paidAt="2026-11-03T18:22:01.123456"))
    assert "Card (Stripe)" in h and "Transaction ID" in h and "pi_3" in h
    assert "November 3, 2026" in h, "a server time with no zone marker is read as UTC, then shown as the local day"


def test_a_paid_row_with_no_paid_date_shows_the_invoice_date_labelled_as_such(run):
    inv = _inv()
    del inv["paidAt"]
    h = _html(run, inv)
    assert "Invoice date" in h and "October 1, 2026" in h and "Date paid" not in h


def test_amount_falls_back_to_the_total_and_balance_never_goes_negative(run):
    inv = _inv()
    del inv["amountPaid"]
    f = run(f"return invReceiptFacts({json.dumps(inv)});")
    assert f["amount"] == 1000 and f["balance"] == 0
    f = run(f"return invReceiptFacts({json.dumps(_inv(amountPaid=1200))});")
    assert f["balance"] == 0
    f = run(f"return invReceiptFacts({json.dumps(_inv(amountPaid=400))});")
    assert f["balance"] == 600


def test_optional_lines_are_not_receipted(run):
    inv = _inv(lineItems=[{"name": "Deck repair", "qty": 1, "unitPrice": 1000},
                          {"name": "Optional stain", "qty": 1, "unitPrice": 300, "optional": True}])
    assert "Optional stain" not in _html(run, inv)


def test_every_user_value_is_escaped(run):
    inv = _inv(invoiceNum=XSS, client={"name": XSS, "company": XSS},
               payment={"method": "check", "reference": XSS},
               lineItems=[{"name": XSS, "qty": 2, "unitPrice": 5}])
    co = {"name": XSS, "phone": XSS, "email": XSS, "address": XSS, "logo": "javascript:alert(1)"}
    for fn in ("invReceiptHtml", "invReceiptDoc"):
        h = run(f"return {fn}({json.dumps(inv)}, 'en', {json.dumps(co)});")
        assert "<script>" not in h and "<img src=x" not in h and "javascript:" not in h, fn
        assert "&lt;script&gt;" in h


def test_a_logo_is_only_an_image_or_https_address(run):
    assert '<img src="https://cdn.example/logo.png"' in _html(run, _inv(), co=dict(CO, logo="https://cdn.example/logo.png"))
    assert "<img" not in _html(run, _inv(), co=dict(CO, logo="http://insecure.example/l.png"))


def test_spanish_is_complete(run, page_text):
    h = _html(run, _inv(installment={"index": 1, "of": 2}), lang="es")
    for want in ("Recibo de la factura #1042", "Monto recibido", "Pago 1 de 2", "3 de noviembre de 2026",
                 "Cheque", "Referencia", "Saldo de esta factura"):
        assert want in h, want
    keys = run("return [Object.keys(MSG_I18N.en).filter(function(k){return /^rc_/.test(k);}), Object.keys(MSG_I18N.es).filter(function(k){return /^rc_/.test(k);})];")
    assert sorted(keys[0]) == sorted(keys[1]) and len(keys[0]) >= 20


def test_the_text_message(run):
    lines = run(f"return invReceiptText({json.dumps(_inv(installment={'index': 2, 'of': 4}))}, 'en', {json.dumps(CO)}, 'https://x.example/invoice.html?token=abc');")
    assert lines[0] == "We received your payment of $1,000.00 for Invoice #1042. Thank you!"
    assert "Payment 2 of 4" in lines and "https://x.example/invoice.html?token=abc" in lines and lines[-1] == "Acme Builders"
    es = run(f"return invReceiptText({json.dumps(_inv())}, 'es', {json.dumps(CO)}, '');")
    assert es[0].startswith("Recibimos su pago") and "Su recibo:" not in es


# ── wiring that must not regress ──────────────────────────────────────────────

def test_the_receipts_page_uses_the_apps_authenticated_call(page_text):
    """It used to read a token expression that was always empty, so the page
    got a 401 and showed the empty state from the day it was added."""
    lines = page_text.split("\n")
    body = _extract(lines, "renderInvReceipts", "function") + _extract(lines, "invLoadReceiptRows", "function")
    assert "fetch(" not in body and "_authToken" not in body
    assert "apiCall('GET', '/api/receipts')" in body


def test_the_rails_receipt_card_opens_the_receipt(page_text):
    body = _extract(page_text.split("\n"), "_ccrRenderCard", "function")
    assert re.search(r"navType\s*===?\s*'receipt'\)\s*\{\s*invOpenReceipt\(navId\)", body)


def test_no_mark_paid_site_bypasses_the_one_writer(page_text):
    """Every by-hand route to Paid goes through invAskPayment or invMarkPaid."""
    lines = page_text.split("\n")
    hits = re.findall(r"status\s*=\s*['\"]paid['\"]", page_text)
    inside = _extract(lines, "invMarkPaid", "function") + _extract(lines, "invKeepArrivedPayment", "function")
    assert len(hits) == 2 == len(re.findall(r"status\s*=\s*['\"]paid['\"]", inside)), \
        "only invMarkPaid and invKeepArrivedPayment may write the paid status"
    assert "invMarkPaid(inv, pay)" in _extract(lines, "invAskPayment", "function")
