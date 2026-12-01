"""A record's number is given out once, and a stored number never changes.

Invoices, quotes, jobs and requests carry a number the app makes up on the
device (INV-12, QT-7, JOB-3, REQ-5). Each device counts by itself, so a second
tab, a second device, a teammate, or a device that had only just signed in
could give two records the same number, and until 2026-11-16 the server stored
whatever it was sent. Production held five sets of records sharing a number
inside one company.

The rule, applied wherever a client writes one of these records (`/api/sync`,
and the POST and PUT routes of the four tables):

    the record is stored and has a number        -> that number stays, whatever was sent
    the record is stored and has no number       -> stored as sent (a stored record is
                                                    never given another number)
    the record is new, its number is free        -> stored as sent
    the record is new, its number is in use      -> it gets the next number
                                                    (the largest in use + 1)
    no usable number, or a sample record         -> stored as sent (nothing to settle)

"In use" means held by another record of the same kind in the same company
(for a person with no company, among their own records). Sample records
(`_sample`, numbered 9901 and up) are left out: they neither block a number nor
push the next one to 9904.

Nothing is refused, so no save is lost. The answer lists what was changed
(`renumbered`); the app puts the number on its copy and tells the person.

Records that already share a number are left exactly as they are: the first
line of the rule is what guarantees that no number a client has seen is changed
by a later save.

Pure functions, no I/O: main.py reads the rows and wires this in, tests call it
directly.
"""

from __future__ import annotations

# table -> (the key inside the record, the typed column that mirrors it)
NUMBERED = {
    "invoices": ("invoiceNum", "invoice_num"),
    "quotes":   ("quoteNum",   "quote_num"),
    "jobs":     ("jobNum",     "job_num"),
    "requests": ("reqNum",     "req_num"),
}

# The typed columns are INTEGER.
MAX_NUMBER = 2_147_483_647


def as_number(value) -> int | None:
    """The record number a value stands for: a whole number from 1 up, else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        n = value
    elif isinstance(value, float) and value == value and value.is_integer():
        n = int(value)
    elif isinstance(value, str) and value.strip().isascii() and value.strip().isdigit() and len(value.strip()) <= 10:
        n = int(value.strip())   # ASCII digits only: "²" and "٣" pass isdigit() and are not numbers here
    else:
        return None
    return n if 1 <= n <= MAX_NUMBER else None


class NoNumberLeft(Exception):
    """A new record's number is taken and the column has no larger number to give."""


def is_sample(row) -> bool:
    """True for a sample record: a row of the narrow read (`_sample` beside the
    column), a whole stored row (`data._sample`), or the record itself."""
    if not isinstance(row, dict):
        return False
    flag = row.get("_sample")
    if flag is None and isinstance(row.get("data"), dict):
        flag = row["data"].get("_sample")
    return flag is True or flag == "true"


def keep_stored(table: str, incoming: dict, stored_number) -> tuple[dict, dict | None]:
    """A record that is already stored keeps its stored number.

    Returns (record to store, change or None). `incoming` is not modified. A
    stored row with no usable number is left as sent: it returns (incoming, None),
    and the caller stores that (a stored record is never settled as a new one).
    """
    key = NUMBERED[table][0]
    held = as_number(stored_number)
    if held is None or as_number(incoming.get(key)) == held:
        return incoming, None
    record = dict(incoming)
    record[key] = held
    return record, {"id": str(incoming.get("id")), "from": as_number(incoming.get(key)), "to": held}


class Numbers:
    """The numbers in use for one kind of record in one company.

    `rows` are the stored rows of that kind the company holds (id, the typed
    column, the sample flag). `settle` is called once for each NEW record being
    written, in order, so two new records in one request cannot take the same
    number either.
    """

    def __init__(self, table: str, rows=None):
        self.table = table
        self.key, self.column = NUMBERED[table]
        self._held: dict[int, set[str]] = {}
        for row in rows or []:
            if not isinstance(row, dict) or is_sample(row):
                continue
            n = as_number(row.get(self.column))
            if n is not None:
                self._held.setdefault(n, set()).add(str(row.get("id")))

    def taken_by_another(self, number: int, record_id) -> bool:
        holders = self._held.get(number)
        return bool(holders) and holders != {str(record_id)}

    def next_number(self) -> int | None:
        """The largest number in use + 1 (1 when none is); None past the column's range."""
        n = (max(self._held) if self._held else 0) + 1
        return n if n <= MAX_NUMBER else None

    def take(self, record_id) -> int | None:
        """Hand out the next number to a record the server itself creates."""
        n = self.next_number()
        if n is not None:
            self._held[n] = {str(record_id)}
        return n

    def settle(self, incoming: dict) -> tuple[dict, dict | None]:
        """A NEW record (no stored row). Callers never pass a record that is stored.

        Returns (record to store, change or None). `incoming` is not modified.
        Raises NoNumberLeft when the number is taken and none is left to give:
        the caller must not store the record under the taken number.
        """
        rec_id = str(incoming.get("id"))
        number = as_number(incoming.get(self.key))
        if number is None or incoming.get("_sample") is True:
            return incoming, None
        if not self.taken_by_another(number, rec_id):
            self._held.setdefault(number, set()).add(rec_id)
            return incoming, None
        free = self.take(rec_id)
        if free is None:
            raise NoNumberLeft(self.table)
        record = dict(incoming)
        record[self.key] = free
        return record, {"id": rec_id, "from": number, "to": free}
