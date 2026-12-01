"""
Tests for backend/money.py — the one server-side definition of what a record
is worth.


So the job of this file is narrow and blunt: prove money.py matches the
dashboard, and prove the charge path agrees with it.

Runnable as:  python backend/tests/test_money.py
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

os.environ.setdefault("SUPABASE_URL", "https://dummy.supabase.co")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "dummy-test-key")

import money


# ─────────────────────────────────────────────────────────────────────────────
# Scenario e — the counterexample from the 2026-09-16 estimating-math audit,
# reused here because every surface in the product has now been checked against
# these exact numbers.
# ─────────────────────────────────────────────────────────────────────────────

BASE = [
    {"name": "Materials", "qty": 10, "unitPrice": 60.75},
    {"name": "Labor",     "qty": 40, "unitPrice": 74.25},
]
OPTIONAL = {"name": "Deck upgrade", "qty": 1, "unitPrice": 2025.00, "optional": True}
SCENARIO_E = {"lineItems": BASE + [OPTIONAL], "tax": 1.4009}


def test_scenario_e_excludes_the_optional_line():
    assert money.invoice_total(SCENARIO_E) == 3627.62
    assert money.quote_total(SCENARIO_E) == 3627.62


def test_optional_subtotal_reports_what_is_on_offer():
    """Excluding the add-on from the total is only half of it — the contractor
    still needs to know it exists and what it is worth."""
    assert money.optional_subtotal(SCENARIO_E) == 2025.00


def test_optional_and_base_are_complementary():
    both = money.line_items_subtotal(SCENARIO_E) + money.optional_subtotal(SCENARIO_E)
    assert both == sum(li["qty"] * li["unitPrice"] for li in SCENARIO_E["lineItems"])


# ─────────────────────────────────────────────────────────────────────────────
# Conventions that have each been a real bug
# ─────────────────────────────────────────────────────────────────────────────

def test_missing_qty_is_worth_nothing_not_one_unit():
    """Six backend sites used `or 1` until 2026-09-18, so a line the contractor
    saw as $0 billed as one unit."""
    assert money.invoice_total({"lineItems": [{"unitPrice": 500.0}]}) == 0.0


def test_percent_and_dollar_discount_agree_when_equivalent():
    base = {"lineItems": [{"qty": 1, "unitPrice": 1000.0}], "tax": 10}
    pct = dict(base, discount=10, discountType="percent")
    dol = dict(base, discount=100, discountType="dollar")
    assert money.invoice_total(pct) == money.invoice_total(dol) == 990.00


def test_over_deposited_invoice_clamps_at_zero():
    """The SPA clamps with Math.max(0, ...); three main.py builders did not,
    which emailed customers a negative amount due."""
    inv = {"lineItems": [{"qty": 1, "unitPrice": 100.0}], "deposits": 500.0}
    assert money.invoice_total(inv) == 0.0


def test_deposits_reduce_the_balance():
    inv = {"lineItems": [{"qty": 1, "unitPrice": 1000.0}], "deposits": 400.0}
    assert money.invoice_total(inv) == 600.00


def test_job_contract_value_is_the_agreed_figure_not_the_raw_sum():
    """
    jobTotalPrice is the raw line-item sum; jobContractTotal applies discount
    and tax. Jobs carry both, so they differ by real money — and "contract
    value" means what the client signed.
    """
    job = {"lineItems": [{"qty": 1, "unitPrice": 10000.0}],
           "discount": 500, "discountType": "dollar", "tax": 8.25}
    assert money.job_contract_value(job) == 10283.75   # not 10000.00


# ─────────────────────────────────────────────────────────────────────────────
# Row vs data blob — a bug I introduced while writing this module
# ─────────────────────────────────────────────────────────────────────────────

def test_accepts_a_supabase_row_or_its_data_blob():
    """
    Callers across five modules pass sometimes a row and sometimes its `data`.
    Reading the wrong one returns a confident 0 — the exact failure mode this
    module exists to end, and one I reintroduced here before the enforced tests
    caught it.
    """
    blob = {"lineItems": [{"qty": 1, "unitPrice": 15000}]}
    row  = {"id": "inv-1", "status": "paid", "data": blob}
    assert money.invoice_total(row) == money.invoice_total(blob) == 15000.0

    job_row = {"id": "j1", "data": {"lineItems": [{"qty": 1, "unitPrice": 45000}]}}
    assert money.job_contract_value(job_row) == 45000.0


# ─────────────────────────────────────────────────────────────────────────────
# Change orders
# ─────────────────────────────────────────────────────────────────────────────

CO_JOB = {"changeOrders": [
    {"status": "draft",            "costImpact": 1200},
    {"status": "pending-approval", "costImpact": 3400},
    {"status": "approved",         "costImpact": 5000},
    {"status": "rejected",         "costImpact": 900},
    {"status": "void",             "costImpact": 700},
    {"status": "draft",            "costImpact": -500},   # a deduction
    {"costImpact": 250},                                   # no status at all
    {"status": "in_review",        "costImpact": 100},     # a value never written
]}


def test_open_means_awaiting_a_decision():
    s = money.change_order_totals(CO_JOB)
    assert s["open_count"] == 5          # draft + pending-approval + unknown + absent
    assert s["open_dollars"] == 4450.00  # signed: the -500 deduction reduces it


def test_nothing_is_ever_silently_dropped():
    """
    The SPA version used `if (!slot) return;`, so an unrecognised status
    vanished from the count. Absent and legacy statuses must land in draft.
    """
    s = money.change_order_totals(CO_JOB)
    assert s["total_count"] == len(CO_JOB["changeOrders"])
    by = s["by_status"]
    assert sum(v["count"] for v in by.values()) == s["total_count"]


def test_approved_is_reported_separately():
    s = money.change_order_totals(CO_JOB)
    assert s["approved_count"] == 1
    assert s["approved_dollars"] == 5000.00


def test_never_raises_on_hostile_input():
    for bad in (None, {}, [], "nope", 42,
                {"lineItems": "not-a-list"},
                {"lineItems": [None, "x", 7]},
                {"lineItems": [{"qty": {"a": 1}, "unitPrice": [2]}]},
                {"lineItems": [{"qty": True, "unitPrice": "12.50"}]},
                {"lineItems": [{"qty": 1, "unitPrice": 10}], "discount": "abc", "tax": None}):
        money.invoice_total(bad)
        money.quote_total(bad)
        money.job_contract_value(bad)
        money.change_order_totals(bad)


def test_numeric_strings_are_coerced_like_the_spa():
    """JS `(x||0)*(y||0)` coerces "3" — Python must too, or the same row totals
    differently on the two sides."""
    assert money.invoice_total({"lineItems": [{"qty": "3", "unitPrice": "10"}]}) == 30.0


def test_a_boolean_qty_is_not_one():
    """`True * price` is a Python trap that JS does not share."""
    assert money.invoice_total({"lineItems": [{"qty": True, "unitPrice": 100}]}) == 0.0


# ─────────────────────────────────────────────────────────────────────────────
# The charge path must agree with the shared definition
# ─────────────────────────────────────────────────────────────────────────────

def test_stripe_charge_agrees_with_money_module():
    """
    _invoice_total_cents delegates to money.invoice_total and adds only the
    cents conversion and Stripe's $0.50 floor. If these ever disagree, the
    customer is charged something other than what every screen shows.
    """
    import main
    for inv in (SCENARIO_E,
                {"lineItems": [{"qty": 1, "unitPrice": 1000.0}], "discount": 10,
                 "discountType": "percent", "tax": 10},
                {"lineItems": [{"qty": 1, "unitPrice": 1000.0}], "deposits": 400.0}):
        expected = max(50, int(round(money.invoice_total(inv) * 100)))
        assert main._invoice_total_cents(inv) == expected


def _main() -> int:
    import traceback
    fails = []
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"  PASS  {name}")
            except Exception:
                fails.append(name)
                print(f"  FAIL  {name}")
                traceback.print_exc()
    print()
    if fails:
        print(f"FAILED: {len(fails)}")
        return 1
    print("OK — all checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(_main())
