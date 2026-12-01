"""
The one server-side definition of what a record is worth.

WHY THIS EXISTS
---------------
This product computes every total on the fly from `lineItems` and persists none
of them. There is no `data.total` on an invoice, no `data.contractValue` on a
job, no `data.amount` on a change order — those keys have never been written by
anything.

Totals are not written down. They are derived, once, here.

THE RULE
--------
Every function below is a faithful port of the SPA function that the contractor
actually sees, named in its docstring. If you change one, change the other in the
same commit, or the server starts disagreeing with the dashboard.

That is not hypothetical. In the week before this module existed, this codebase
shipped four disagreeing change-order counts on one screen, five disagreeing
optional-line surfaces, and six independently-written copies of the invoice
total. A second copy of a money formula is the recurring defect here, not an
edge case.

"""

from __future__ import annotations

from typing import Any

__all__ = [
    "line_items_subtotal",
    "optional_subtotal",
    "invoice_total",
    "quote_total",
    "job_contract_value",
    "change_order_totals",
    "CHANGE_ORDER_OPEN_STATUSES",
]


def _num(v: Any) -> float:
    """
    Coerce a JSONB value to a float the way the SPA's `(x||0)` does.

    Deliberately total: these dicts come from `data JSONB` that a client wrote,
    so a string, None, bool or dict is possible and must not raise.
    """
    if v is None or isinstance(v, bool):
        return 0.0
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _entity(x: Any) -> dict:
    """
    Accept either a raw Supabase row or its `data` blob.

    Rows are `{id, user_id, status, ..., data: {...}}` and the dashboard writes
    every money field into `data`. Callers across five modules pass sometimes one
    shape and sometimes the other, so normalising here removes a whole class of
    "reads the wrong dict and silently returns 0" — which is precisely the bug
    this module exists to end, and which I reintroduced once while writing it.
    """
    if not isinstance(x, dict):
        return {}
    d = x.get("data")
    if isinstance(d, dict):
        return d
    if isinstance(d, str):
        try:
            import json as _json
            parsed = _json.loads(d)
            return parsed if isinstance(parsed, dict) else x
        except Exception:
            return x
    return x


def _rows(entity: Any) -> list[dict]:
    """The `lineItems` array, defensively."""
    e = _entity(entity)
    items = e.get("lineItems")
    return [li for li in items if isinstance(li, dict)] if isinstance(items, list) else []


def line_items_subtotal(entity: Any) -> float:
    """
    Sum of non-optional lines.

    Port of `invSubtotal` / `quoteSubtotal` (dashboard.html) — both are the same
    reduce, and `jobContractTotal` opens with it inline.
    """
    return sum(_num(li.get("qty")) * _num(li.get("unitPrice"))
               for li in _rows(entity) if not li.get("optional"))


def optional_subtotal(entity: Any) -> float:
    """
    Sum of the optional lines only — what is on offer but not agreed.

    Port of `quoteOptionalTotal`. Kept because "we quoted X, with Y more on the
    table" is a real question, and without this the only way to answer it is to
    re-derive the filter somewhere else.
    """
    return sum(_num(li.get("qty")) * _num(li.get("unitPrice"))
               for li in _rows(entity) if li.get("optional"))


def _discounted_taxed_total(entity: Any, subtotal: float) -> float:
    """Shared tail of all three totals: discount, then tax net of discount, clamped."""
    e = _entity(entity)
    raw = _num(e.get("discount"))
    discount = subtotal * raw / 100 if e.get("discountType") == "percent" else raw
    tax = (subtotal - discount) * _num(e.get("tax")) / 100
    return max(0.0, subtotal - discount + tax)


def invoice_total(inv: Any) -> float:
    """
    What the customer owes on an invoice.

    Port of `invCalcTotal` (dashboard.html), including the deposits subtraction
    and the `Math.max(0, …)` clamp. `_invoice_total_cents` in main.py — the
    figure Stripe and PayPal actually charge — delegates here and applies its own
    cents conversion and Stripe's $0.50 minimum at the call site.

    The clamp matters: three invoice builders in main.py omitted it until this
    module landed, so an over-deposited invoice read $0.00 in the dashboard and
    emailed the customer a NEGATIVE amount due.
    """
    sub = line_items_subtotal(inv)
    total = _discounted_taxed_total(inv, sub)
    deposits = _num(_entity(inv).get("deposits"))
    return round(max(0.0, total - deposits), 2)


def quote_total(q: Any) -> float:
    """
    What a quote comes to. Port of `quoteCalcTotal` (dashboard.html).

    No deposits term — a quote has none.
    """
    return round(_discounted_taxed_total(q, line_items_subtotal(q)), 2)


def job_contract_value(job: Any) -> float:
    """
    What the client agreed to for this job.

    Port of `jobContractTotal` (dashboard.html), which is deliberately NOT
    `jobTotalPrice`. `jobTotalPrice` is the raw line-item sum with no discount
    and no tax; jobs genuinely carry both, so the two differ by real money.
    This is the number a customer signed, which is what "contract value" means
    to everyone who asks the question.

    Rounds to cents like the SPA's `_jobPlanR2`.
    """
    return round(_discounted_taxed_total(job, line_items_subtotal(job)), 2)


# A change order in one of these states is proposed but not yet answered — which
# is what an "open change order" means to a contractor.
CHANGE_ORDER_OPEN_STATUSES = ("draft", "pending-approval")


def change_order_totals(job: Any) -> dict[str, Any]:
    """
    Counts and signed dollars for a job's change orders, by status.

    Port of `_msChangeOrderSummary` (dashboard.html), added 2026-09-19 for the
    same reason as this module: four surfaces were each answering "how many
    change orders?" differently.

    Money comes from `costImpact`, which is SIGNED — the form's own placeholder
    is "0.00 (use - for deductions)" — so a deduction correctly reduces the
    total.

    The real enum is draft | pending-approval | approved | rejected | void,
    defaulting to draft. An unrecognised or missing status is counted as a draft
    rather than dropped: the version of this logic that shipped in the SPA used
    `if (!slot) return;` and silently lost rows.
    """
    cos = _entity(job).get("changeOrders")
    cos = [c for c in cos if isinstance(c, dict)] if isinstance(cos, list) else []

    buckets = {k: {"count": 0, "dollars": 0.0}
               for k in ("draft", "pending-approval", "approved", "rejected", "void")}
    for co in cos:
        status = str(co.get("status") or "draft")
        if status not in buckets:
            status = "draft"
        buckets[status]["count"] += 1
        buckets[status]["dollars"] += _num(co.get("costImpact"))

    open_count = sum(buckets[s]["count"] for s in CHANGE_ORDER_OPEN_STATUSES)
    open_dollars = sum(buckets[s]["dollars"] for s in CHANGE_ORDER_OPEN_STATUSES)

    return {
        "by_status": {k: {"count": v["count"], "dollars": round(v["dollars"], 2)}
                      for k, v in buckets.items()},
        "open_count": open_count,
        "open_dollars": round(open_dollars, 2),
        "approved_count": buckets["approved"]["count"],
        "approved_dollars": round(buckets["approved"]["dollars"], 2),
        "total_count": len(cos),
    }
