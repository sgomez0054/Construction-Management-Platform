"""A payment the server holds is never undone by a save that did not know about it.

The app saves an invoice by sending its whole copy of the record. A copy that was
loaded before a payment arrived (an invoice form left open, a tab in the
background, a second device, a retry of a save that failed, an older backup being
restored) still says "sent", and until 2026-11-15 the server stored that over the
paid record: the status went back to unpaid and the paid date, amount and method
were dropped. A Stripe or PayPal payment could not repair itself afterwards,
because a re-delivered webhook event is ignored as already processed.

A deliberate "mark as unpaid" sends exactly the same record, so the request has
to say which payment the sender knew about. The app adds one field to an invoice
that is not paid when this device's last synced copy of it WAS paid:

    _payBase   the `paidAt` of that synced copy ("paid" when it had no date)

The rule, applied wherever a client writes an invoice (`/api/sync`, and
`PUT /api/invoices/{id}`):

    stored copy not paid, or incoming copy paid   -> store what was sent
    stored paid, incoming not, _payBase matches   -> the sender knew: store what was sent
    stored paid, incoming not, no match           -> keep `status` and the paid fields
                                                     from the stored copy, store the rest

Nothing is refused: the user's other edits are saved, and the payment stays.
`_payBase` is never stored.

Pure functions, no I/O: main.py wires them in, tests call them directly.
"""

from __future__ import annotations

# What a payment adds to an invoice. Must equal INV_PAID_KEYS in dashboard.html
# (tests/test_invoice_guard.py compares the two lists).
PAID_KEYS = ("paidAt", "amountPaid", "payment", "receiptSentAt", "receiptSentVia")

# Wire-only: how the sender names the payment its copy was based on.
BASE_KEY = "_payBase"

NO_DATE = "paid"


def _blank(value) -> bool:
    return value is None or value == ""


def payment_name(stored: dict) -> str:
    """How a copy that knows this stored payment names it."""
    paid_at = stored.get("paidAt")
    return NO_DATE if _blank(paid_at) or paid_at is False else str(paid_at)


def keep_payment(stored_data, incoming) -> tuple[dict, bool]:
    """Return (record to store, True when the stored payment was kept over the incoming copy).

    `stored_data` is the invoice's stored `data` (None or {} when there is no row
    yet). `incoming` is the record the client sent. Neither is modified.
    """
    record = dict(incoming) if isinstance(incoming, dict) else {}
    base = record.pop(BASE_KEY, None)

    if not isinstance(stored_data, dict) or stored_data.get("status") != "paid":
        return record, False          # nothing recorded to protect
    if record.get("status") == "paid":
        return record, False          # still paid: an ordinary edit of a paid invoice
    if isinstance(base, (str, int, float)) and not isinstance(base, bool) and str(base) == payment_name(stored_data):
        return record, False          # the sender knew this payment: a deliberate change

    # The sender did not know about the payment. Its other edits are saved.
    record["status"] = "paid"
    for key in PAID_KEYS:
        value = stored_data.get(key)
        if _blank(value):
            record.pop(key, None)
        else:
            record[key] = value
    return record, True


def kept_view(record: dict) -> dict:
    """What the app needs to show a kept payment: the id, the status, the paid fields."""
    out = {"id": record.get("id"), "status": "paid"}
    for key in PAID_KEYS:
        value = record.get(key)
        if not _blank(value):
            out[key] = value
    return out
