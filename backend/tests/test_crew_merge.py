"""
"""
from crew_merge import (
    HOURSLOG_CAP, merge_crew_member, keep_frozen_pay, redact_crew_data, touched_weeks,
)

W = "2026-W44"


def _h(date, hours, job="J1", mt=None, week=W):
    e = {"weekOf": week, "date": date, "jobId": job, "hours": hours}
    if mt is not None:
        e["_mt"] = mt
    return e


def _cells(rec):
    return {(e.get("date"), e.get("jobId")): e["hours"] for e in rec["hoursLog"]}


# ── hours ──

def test_two_managers_on_different_days_both_survive():
    """The audit G4 case: A logs Monday, B logs Tuesday on the same worker."""
    stored = {"id": "CRW-1", "hoursLog": [_h("2026-10-27", 6, mt=200)]}          # B's save landed first
    incoming = {"id": "CRW-1", "hoursLog": [_h("2026-10-26", 8, mt=210)]}        # A never saw Tuesday
    assert _cells(merge_crew_member(incoming, stored)) == {("2026-10-26", "J1"): 8, ("2026-10-27", "J1"): 6}


def test_same_cell_newer_edit_wins_either_way():
    stored = {"hoursLog": [_h("2026-10-26", 10, mt=300)]}
    assert _cells(merge_crew_member({"hoursLog": [_h("2026-10-26", 8, mt=200)]}, stored)) == {("2026-10-26", "J1"): 10}
    assert _cells(merge_crew_member({"hoursLog": [_h("2026-10-26", 8, mt=400)]}, stored)) == {("2026-10-26", "J1"): 8}


def test_unstamped_entries_keep_last_writer_wins():
    """A client that predates _mt: a tie (0 vs 0) goes to the incoming copy."""
    stored = {"hoursLog": [_h("2026-10-26", 10)]}
    assert _cells(merge_crew_member({"hoursLog": [_h("2026-10-26", 8)]}, stored)) == {("2026-10-26", "J1"): 8}


def test_stale_unstamped_copy_does_not_beat_a_stamped_edit():
    stored = {"hoursLog": [_h("2026-10-26", 10, mt=300)]}
    assert _cells(merge_crew_member({"hoursLog": [_h("2026-10-26", 8)]}, stored)) == {("2026-10-26", "J1"): 10}


def test_tombstone_deletes_and_a_later_re_add_survives():
    stored = {"hoursLog": [_h("2026-10-26", 8, mt=100), _h("2026-10-27", 6, mt=100)]}
    inc = {"hoursLog": [_h("2026-10-27", 6, mt=100)], "hoursGone": {"2026-10-26|J1": 150}}
    out = merge_crew_member(inc, stored)
    assert _cells(out) == {("2026-10-27", "J1"): 6}
    assert out["hoursGone"] == {"2026-10-26|J1": 150}
    # someone re-enters Monday after the deletion: newer than the tombstone, so it stays
    again = merge_crew_member({"hoursLog": [_h("2026-10-26", 5, mt=200)]}, out)
    assert _cells(again)[("2026-10-26", "J1")] == 5


def test_missing_cell_without_tombstone_is_a_teammates_and_is_kept():
    stored = {"hoursLog": [_h("2026-10-26", 8, mt=100)]}
    assert _cells(merge_crew_member({"hoursLog": []}, stored)) == {("2026-10-26", "J1"): 8}


def test_legacy_undated_entries_are_never_lost_or_doubled():
    leg = {"weekOf": "2026-W10", "jobId": "J1", "hours": 12}
    stored = {"hoursLog": [leg, dict(leg)]}       # two identical week-level entries
    out = merge_crew_member({"hoursLog": [dict(leg)]}, stored)
    assert sum(e["hours"] for e in out["hoursLog"]) == 24


def test_approved_week_is_frozen_whatever_the_client_sends():
    stored = {"hoursLog": [_h("2026-10-26", 8, mt=100)]}
    inc = {"hoursLog": [_h("2026-10-26", 12, mt=999), _h("2026-10-27", 9, mt=999)],
           "hoursGone": {"2026-10-26|J1": 5000}}
    out = merge_crew_member(inc, stored, locked_weeks={W})
    assert _cells(out) == {("2026-10-26", "J1"): 8}


def test_cap_drops_approved_weeks_first_then_oldest():
    old = [_h(f"2020-01-{d:02d}", 1, week="2020-W01") for d in range(1, 6)]
    approved = [_h(f"2025-{(n // 28) + 1:02d}-{(n % 28) + 1:02d}", 1, job=f"J{n}", week="2025-W99") for n in range(HOURSLOG_CAP)]
    out = merge_crew_member({"hoursLog": old}, {"hoursLog": approved}, locked_weeks={"2025-W99"})
    assert len(out["hoursLog"]) == HOURSLOG_CAP
    assert sum(1 for e in out["hoursLog"] if e["weekOf"] == "2020-W01") == 5     # unapproved kept


# ── adjustments / activity ──

def test_adjustments_union_by_id_minus_tombstones():
    a1 = {"id": "ADJ-1", "weekOf": W, "amount": 50, "createdAt": "2026-10-26T10:00:00Z"}
    a2 = {"id": "ADJ-2", "weekOf": W, "amount": 20, "createdAt": "2026-10-27T10:00:00Z"}
    stored = {"payAdjustments": [a1]}
    out = merge_crew_member({"payAdjustments": [a2]}, stored)
    assert [a["id"] for a in out["payAdjustments"]] == ["ADJ-2", "ADJ-1"]
    out2 = merge_crew_member({"payAdjustments": [a2], "adjGone": {"ADJ-1": 1}}, out)
    assert [a["id"] for a in out2["payAdjustments"]] == ["ADJ-2"]


def test_activity_union_newest_25():
    stored = {"activityLog": [{"action": "a", "at": f"2026-10-01T00:00:{n:02d}Z"} for n in range(20)]}
    inc = {"activityLog": [{"action": "b", "at": f"2026-10-02T00:00:{n:02d}Z"} for n in range(10)]}
    out = merge_crew_member(inc, stored)
    assert len(out["activityLog"]) == 25 and out["activityLog"][0]["action"] == "b"


# ── wages ──

def test_caller_without_wages_keeps_the_stored_pay():
    stored = {"hourlyRate": 30, "payAdjustments": [{"id": "ADJ-1", "weekOf": W}], "externalEmployeeId": {"gusto": "9"}}
    out = merge_crew_member({"name": "Ana", "hourlyRate": 99}, stored, can_see_wages=False)
    assert out["hourlyRate"] == 30 and out["externalEmployeeId"] == {"gusto": "9"}
    assert [a["id"] for a in out["payAdjustments"]] == ["ADJ-1"]


def test_redacted_copy_saved_back_by_a_wage_viewer_cannot_erase_the_rate():
    stored = {"hourlyRate": 30}
    out = merge_crew_member({"name": "Ana", "_wagesHidden": True}, stored, can_see_wages=True)
    assert out["hourlyRate"] == 30 and "_wagesHidden" not in out


def test_wage_viewer_sets_the_rate():
    assert merge_crew_member({"hourlyRate": 35}, {"hourlyRate": 30})["hourlyRate"] == 35


def test_new_member_from_a_non_viewer_carries_no_pay():
    out = merge_crew_member({"id": "CRW-9", "hourlyRate": 50}, None, can_see_wages=False)
    assert "hourlyRate" not in out


def test_redaction_strips_pay_and_frozen_pay_only():
    m = redact_crew_data({"id": "CRW-1", "name": "Ana", "hourlyRate": 30, "payAdjustments": [], "hoursLog": [1]})
    assert m == {"id": "CRW-1", "name": "Ana", "hoursLog": [1], "_wagesHidden": True}
    p = redact_crew_data({"id": "CRWPAY-x", "subType": "payroll_period", "status": "approved", "members": {"a": 1}})
    assert "members" not in p and p["_wagesHidden"] is True and p["status"] == "approved"
    sub = {"id": "SUB-1", "subType": "subcontractor", "hourlyRate": 80}
    assert redact_crew_data(sub) is sub


def test_frozen_pay_kept_only_while_still_approved():
    stored = {"status": "approved", "members": {"CRW-1": {"totalPay": 480}}}
    kept = keep_frozen_pay({"status": "approved", "_wagesHidden": True}, stored)
    assert kept["members"] == {"CRW-1": {"totalPay": 480}} and "_wagesHidden" not in kept
    reopened = keep_frozen_pay({"status": "reopened", "_wagesHidden": True}, stored)
    assert "members" not in reopened


def test_touched_weeks_names_only_changed_weeks():
    stored = {"hoursLog": [_h("2026-10-26", 8), _h("2026-10-19", 8, week="2026-W43")]}
    inc = {"hoursLog": [_h("2026-10-26", 8), _h("2026-10-19", 9, week="2026-W43")]}
    assert touched_weeks(inc, stored) == {"2026-W43"}
    assert touched_weeks({"hoursLog": stored["hoursLog"], "hoursGone": {"2026-10-26|J1": 5}}, stored) == {W}
