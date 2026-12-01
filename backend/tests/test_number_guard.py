"""number_guard.py: a record's number is given out once, and a stored number never changes.

The rule alone, with no server around it. Where it is applied (both columns, the
answer, the broadcast, the single-record routes) is pinned in
test_routes_security.py::TestARecordNumberIsGivenOutOnce; the app's half in
test_number_rules.py.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import number_guard as ng  # noqa: E402


def rows(*pairs, column="invoice_num"):
    return [{"id": rid, column: num} for rid, num in pairs]


def numbers(*pairs, table="invoices"):
    return ng.Numbers(table, rows(*pairs, column=ng.NUMBERED[table][1]))


# ── what counts as a number ────────────────────────────────────────────────────

@pytest.mark.parametrize("value,expected", [
    (1, 1), (12, 12), (9904, 9904), (12.0, 12), ("12", 12), (" 7 ", 7), (ng.MAX_NUMBER, ng.MAX_NUMBER),
    (0, None), (-3, None), (12.5, None), (None, None), ("", None), ("INV-12", None), ("1e3", None),
    (True, None), (False, None), ([12], None), ({"n": 12}, None), (float("nan"), None), (float("inf"), None),
    (ng.MAX_NUMBER + 1, None), ("99999999999", None),
    ("\u00b2", None), ("\u0663", None), ("\u2460", None),   # isdigit() says yes to these; they are not numbers here
])
def test_a_number_is_a_whole_number_from_one_up(value, expected):
    assert ng.as_number(value) == expected


def test_the_four_numbered_kinds_and_their_columns():
    assert ng.NUMBERED == {
        "invoices": ("invoiceNum", "invoice_num"), "quotes": ("quoteNum", "quote_num"),
        "jobs": ("jobNum", "job_num"), "requests": ("reqNum", "req_num"),
    }


# ── a stored number stays ──────────────────────────────────────────────────────

def test_a_stored_number_stays_whatever_was_sent():
    incoming = {"id": "a", "invoiceNum": 99, "subject": "edited"}
    record, change = ng.keep_stored("invoices", incoming, 12)
    assert record == {"id": "a", "invoiceNum": 12, "subject": "edited"}
    assert change == {"id": "a", "from": 99, "to": 12}
    assert incoming["invoiceNum"] == 99                      # the input is not modified


@pytest.mark.parametrize("sent", [None, "", 0, "abc"])
def test_a_stored_number_is_put_back_on_a_copy_that_lost_it(sent):
    record, change = ng.keep_stored("quotes", {"id": "q", "quoteNum": sent}, 7)
    assert record["quoteNum"] == 7 and change == {"id": "q", "from": None, "to": 7}


def test_the_same_number_is_not_a_change():
    incoming = {"id": "a", "invoiceNum": 12}
    record, change = ng.keep_stored("invoices", incoming, 12)
    assert record is incoming and change is None
    # the same number written as text is still the same number, and is left as sent
    as_text = {"id": "a", "invoiceNum": "12"}
    assert ng.keep_stored("invoices", as_text, 12) == (as_text, None)


@pytest.mark.parametrize("stored", [None, 0, "", "x"])
def test_a_stored_row_with_no_number_is_left_as_sent(stored):
    """A stored record is never settled as a new one: main.py stores what this returns."""
    incoming = {"id": "a", "invoiceNum": 5}
    assert ng.keep_stored("invoices", incoming, stored) == (incoming, None)


# ── a new record ───────────────────────────────────────────────────────────────

def test_a_free_number_is_stored_as_sent():
    n = numbers(("a", 12), ("b", 14))
    incoming = {"id": "new", "invoiceNum": 13}
    record, change = n.settle(incoming)
    assert record is incoming and change is None


def test_a_taken_number_becomes_the_largest_in_use_plus_one():
    n = numbers(("a", 12), ("b", 14))
    incoming = {"id": "new", "invoiceNum": 12, "subject": "Deck"}
    record, change = n.settle(incoming)
    assert record == {"id": "new", "invoiceNum": 15, "subject": "Deck"}
    assert change == {"id": "new", "from": 12, "to": 15}
    assert incoming["invoiceNum"] == 12


def test_the_next_number_is_above_the_largest_not_in_a_gap():
    """A gap may be a deleted record's number that a client still holds on paper."""
    n = numbers(("a", 1), ("b", 2), ("c", 40))
    assert n.settle({"id": "new", "invoiceNum": 2})[0]["invoiceNum"] == 41


def test_two_new_records_cannot_take_one_number():
    n = numbers(("a", 12))
    first, c1 = n.settle({"id": "n1", "invoiceNum": 20})
    second, c2 = n.settle({"id": "n2", "invoiceNum": 20})
    third, c3 = n.settle({"id": "n3", "invoiceNum": 21})
    assert (first["invoiceNum"], second["invoiceNum"], third["invoiceNum"]) == (20, 21, 22)
    assert c1 is None and c2 == {"id": "n2", "from": 20, "to": 21} and c3 == {"id": "n3", "from": 21, "to": 22}


def test_a_record_sent_twice_keeps_the_number_it_was_given():
    """A retry of a save that did land: the record's own row holds the number."""
    n = numbers(("new", 12), ("a", 11))
    incoming = {"id": "new", "invoiceNum": 12}
    assert n.settle(incoming) == (incoming, None)


def test_records_that_already_share_a_number_do_not_block_each_other():
    n = numbers(("a", 12), ("c", 12))
    assert n.taken_by_another(12, "a") and n.taken_by_another(12, "c")     # each is held by another…
    assert ng.keep_stored("invoices", {"id": "a", "invoiceNum": 12}, 12)[1] is None   # …and neither is moved


@pytest.mark.parametrize("value", [None, 0, -1, "", "INV-3", 2.5, True])
def test_a_record_with_no_usable_number_is_left_as_sent(value):
    n = numbers(("a", 12))
    incoming = {"id": "new", "invoiceNum": value}
    assert n.settle(incoming) == (incoming, None)


def test_the_first_record_of_a_company_keeps_its_number():
    n = numbers()
    incoming = {"id": "new", "invoiceNum": 1}
    assert n.settle(incoming) == (incoming, None)
    assert n.next_number() == 2


# ── sample records ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("row", [
    {"id": "s", "invoice_num": 9901, "_sample": True},                    # the narrow read
    {"id": "s", "invoice_num": 9901, "_sample": "true"},                  # as text
    {"id": "s", "invoice_num": 9901, "data": {"_sample": True}},          # a whole row
])
def test_sample_rows_hold_no_number(row):
    n = ng.Numbers("invoices", [{"id": "a", "invoice_num": 12}, row])
    assert n.next_number() == 13
    assert not n.taken_by_another(9901, "new")


@pytest.mark.parametrize("flag", [None, False, "false", 0, ""])
def test_a_row_is_a_sample_only_when_it_says_so(flag):
    n = ng.Numbers("invoices", [{"id": "a", "invoice_num": 9904, "_sample": flag}])
    assert n.next_number() == 9905


def test_a_sample_record_being_stored_is_never_renumbered():
    n = numbers(("a", 9901))
    incoming = {"id": "inv-sample-1", "invoiceNum": 9901, "_sample": True}
    assert n.settle(incoming) == (incoming, None)
    assert not n.taken_by_another(9902, "x") and n.next_number() == 9902   # and it took nothing


# ── the server's own records ───────────────────────────────────────────────────

def test_the_server_takes_the_next_number_for_a_record_it_creates():
    n = numbers(("r1", 4), ("r2", 9), table="requests")
    assert n.take("r-new") == 10
    assert n.take("r-new-2") == 11
    assert n.settle({"id": "late", "reqNum": 10})[0]["reqNum"] == 12


def test_nothing_is_handed_out_past_the_columns_range():
    n = numbers(("a", ng.MAX_NUMBER))
    assert n.next_number() is None and n.take("x") is None
    with pytest.raises(ng.NoNumberLeft):                      # never stored under the taken number
        n.settle({"id": "new", "invoiceNum": ng.MAX_NUMBER})
    free = {"id": "new", "invoiceNum": 7}
    assert n.settle(free) == (free, None)                     # a free number is still fine


# ── shape ──────────────────────────────────────────────────────────────────────

def test_rows_that_are_not_rows_are_ignored():
    n = ng.Numbers("jobs", [None, "x", 3, {"id": "j", "job_num": None}, {"id": "k", "job_num": "abc"}, {"id": "m", "job_num": 6}])
    assert n.next_number() == 7


def test_each_kind_reads_its_own_key_and_column():
    for table, (key, column) in ng.NUMBERED.items():
        n = ng.Numbers(table, [{"id": "a", column: 3}])
        record, change = n.settle({"id": "new", key: 3})
        assert record[key] == 4 and change == {"id": "new", "from": 3, "to": 4}, table


def test_the_module_reads_and_writes_nothing():
    src = Path(ng.__file__).read_text(encoding="utf-8")
    for needle in ("get_db", "supabase", ".table(", "import requests", "httpx", "open("):
        assert needle not in src, needle
