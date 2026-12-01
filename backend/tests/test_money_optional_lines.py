"""
Money-path tests for optional line items.

An estimate/quote line flagged `optional` is an add-on the customer was SHOWN but
never accepted. It must never reach a total the customer pays.

These helpers had no test coverage before 2026-09-17, which is how the following
shipped: `convertQuoteToJob` dropped the `optional` flag, `convertJobToInvoice`
then billed the add-on, and `_invoice_total_cents` charged the card for it. In the
reference scenario that was a **$2,053.37 overcharge** on a $3,627.62 job.

The frontend leak is fixed at the conversion boundary; these tests pin the
server-side arithmetic, including the deliberately-redundant guard in
`_invoice_total_cents` that makes "an optional line is never charged" hold by
construction rather than by every conversion path staying correct.

No network, no Supabase — dummy env vars before importing main, same trick as
test_routes_security.py and the CI boot smoke test.
"""

import os

os.environ.setdefault("SUPABASE_URL", "https://dummy.supabase.co")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "dummy-test-key")

import pytest

import main


# ── Reference scenario ─────────────────────────────────────────────────────────
# Estimate: materials 10 x $45 @ 8.25%, labor 40 x $55 (tax exempt), one OPTIONAL
# line 1 x $1,500 @ 8.25%, markup 35%. After estConvertToQuote that becomes the
# lines below with a blended effective tax rate of 1.4009%.
#
# Correct customer total: $3,627.62.  Before the fix the job route billed $5,680.99.

BASE_LINES = [
    {"name": "Materials", "qty": 10, "unitPrice": 60.75},
    {"name": "Labor",     "qty": 40, "unitPrice": 74.25},
]
OPTIONAL_LINE = {"name": "Deck upgrade", "qty": 1, "unitPrice": 2025.00, "optional": True}

SCENARIO_E = {
    "quoteNum": 1042,
    "currency": "$",
    "tax": 1.4009,
    "client": {"name": "Dana Whitfield"},
    "lineItems": BASE_LINES + [OPTIONAL_LINE],
}

CORRECT_CENTS = 362762
WRONG_CENTS   = 568099          # what it charged before the fix


def _inv(**over):
    inv = {"lineItems": BASE_LINES + [OPTIONAL_LINE], "tax": 1.4009}
    inv.update(over)
    return inv


# ── _invoice_total_cents — this is the amount charged to the card ──────────────

def test_optional_line_is_not_charged_to_the_card():
    assert main._invoice_total_cents(_inv()) == CORRECT_CENTS


def test_optional_line_does_not_reproduce_the_known_overcharge():
    assert main._invoice_total_cents(_inv()) != WRONG_CENTS


def test_charge_matches_an_invoice_that_never_had_the_optional_line():
    """The guard and the conversion filter must agree to the cent."""
    filtered = {"lineItems": BASE_LINES, "tax": 1.4009}
    assert main._invoice_total_cents(_inv()) == main._invoice_total_cents(filtered)


def test_absent_optional_key_is_billed_normally():
    """Legacy rows predate the flag; absent must behave exactly like False."""
    legacy = {"lineItems": [dict(li) for li in BASE_LINES], "tax": 1.4009}
    assert main._invoice_total_cents(legacy) == CORRECT_CENTS


def test_optional_false_is_billed_normally():
    lines = [dict(li) for li in BASE_LINES] + [{"name": "Extra", "qty": 1, "unitPrice": 100.0, "optional": False}]
    got = main._invoice_total_cents({"lineItems": lines, "tax": 0})
    assert got == int(round((607.50 + 2970.00 + 100.0) * 100))


def test_missing_qty_is_worth_nothing_not_one_unit():
    """
    Aligned to quoteSubtotal/invSubtotal in the SPA (`li.qty||0`). Before this the
    backend used `or 1`, so a line the contractor saw as $0 was billed as one unit.
    """
    got = main._invoice_total_cents({"lineItems": [{"name": "No qty", "unitPrice": 500.0}], "tax": 0})
    assert got == 50            # floored to Stripe's $0.50 minimum, not $500.00


def test_an_all_optional_invoice_charges_the_stripe_minimum_not_the_addons():
    """
    Degenerate but important: nothing was accepted, so nothing is owed. The $0.50
    floor is Stripe's minimum charge, NOT the add-on total leaking through.
    """
    inv = {"lineItems": [OPTIONAL_LINE], "tax": 1.4009}
    assert main._invoice_total_cents(inv) == 50


# ── Quote email builders ───────────────────────────────────────────────────────

def test_quote_email_html_total_excludes_optional():
    html = main._build_quote_html(SCENARIO_E, company_name="QA Co", public_url="https://x/y")
    assert "3,627.62" in html
    assert "5,680.99" not in html


def test_quote_email_html_still_tells_the_client_about_the_addon():
    """Silently dropping the line would be worse than the overstatement it replaced."""
    html = main._build_quote_html(SCENARIO_E, company_name="QA Co", public_url="https://x/y")
    assert "Optional add-ons available" in html
    assert "2,025.00" in html


def test_quote_email_text_total_excludes_optional_and_names_the_addon():
    txt = main._build_quote_text(SCENARIO_E, company_name="QA Co", public_url="https://x/y")
    assert "3,627.62" in txt
    assert "5,680.99" not in txt
    assert "2,025.00" in txt
    assert "not included" in txt.lower()


def test_quote_email_omits_the_addon_row_when_there_is_none():
    plain = dict(SCENARIO_E, lineItems=BASE_LINES)
    html = main._build_quote_html(plain, company_name="QA Co", public_url="https://x/y")
    assert "Optional add-ons available" not in html


def test_quote_email_escapes_client_controlled_currency():
    """."""
    evil = dict(SCENARIO_E, currency='"><script>alert(1)</script>')
    html = main._build_quote_html(evil, company_name="QA Co", public_url="https://x/y")
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;" in html


def test_email_total_and_card_charge_agree():
    """
    The customer-visible number and the number Stripe charges must not drift. This
    is the invariant the whole run existed to restore.
    """
    html = main._build_quote_html(SCENARIO_E, company_name="QA Co", public_url="https://x/y")
    assert "3,627.62" in html
    assert main._invoice_total_cents({"lineItems": BASE_LINES, "tax": 1.4009}) == CORRECT_CENTS


# ── Charge-path coverage added 2026-09-20 ─────────────────────────────────────
# Added BEFORE refactoring _invoice_total_cents to delegate to money.py. A
# review of the original 14 tests found that only 8 touch this function at all,
# and that `discountType: "percent"` and `deposits` — two inputs that move the
# amount charged to a customer's card — had ZERO coverage. Delegating a payment
# path with untested inputs is how a refactor quietly changes what someone pays.

def test_percent_discount_on_the_card_charge():
    """A 10% discount on $1,000 with 10% tax charges $990, not $1,090 or $900."""
    inv = {"lineItems": [{"name": "Work", "qty": 1, "unitPrice": 1000.0}],
           "discount": 10, "discountType": "percent", "tax": 10}
    assert main._invoice_total_cents(inv) == 99000


def test_dollar_and_percent_discount_agree_when_equivalent():
    """$100 off and 10% off a $1,000 invoice must charge the same."""
    base = {"lineItems": [{"name": "Work", "qty": 1, "unitPrice": 1000.0}], "tax": 10}
    pct = dict(base, discount=10, discountType="percent")
    dol = dict(base, discount=100, discountType="dollar")
    assert main._invoice_total_cents(pct) == main._invoice_total_cents(dol) == 99000


def test_deposits_reduce_the_card_charge():
    """A $400 deposit on a $1,000 invoice leaves $600 to charge."""
    inv = {"lineItems": [{"name": "Work", "qty": 1, "unitPrice": 1000.0}],
           "deposits": 400.0, "tax": 0}
    assert main._invoice_total_cents(inv) == 60000


def test_over_deposited_invoice_never_charges_a_negative():
    """
    Deposits exceeding the balance must not produce a negative charge.

    The SPA's invCalcTotal clamps with Math.max(0, ...); three invoice builders
    in main.py did not, which is how an over-deposited invoice emailed a
    customer a negative amount due. The charge path floors at Stripe's $0.50
    minimum, so the correct answer here is 50 — never a negative integer.
    """
    inv = {"lineItems": [{"name": "Work", "qty": 1, "unitPrice": 100.0}],
           "deposits": 500.0, "tax": 0}
    assert main._invoice_total_cents(inv) == 50
