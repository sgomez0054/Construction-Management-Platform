"""
Field-level merge and wage withholding for crew-table rows.

A crew member is ONE JSONB row holding the profile AND the payroll history
(``hoursLog``, ``payAdjustments``, ``activityLog``), and the SPA saves the
whole record. Before this module the server replaced the stored row, so two
managers logging hours for the same worker overwrote each other (audit G4),
and a tab running stale code could rewrite a week that payroll had approved.

``merge_crew_member`` merges an incoming crew-member record with its stored
copy:

* ``hoursLog`` per CELL (``date|jobId``). A cell in both copies keeps the newer
  edit (``_mt``, the client's ms timestamp; missing counts as 0 and a tie goes
  to the incoming copy, so a client that predates ``_mt`` behaves as before).
  A cell only in the stored copy is KEPT — it is a teammate's that the sender
  never saw. Deletions travel as tombstones in ``hoursGone`` {cell: ms}: a
  cell whose ``_mt`` is not newer than its tombstone is dropped. Legacy
  undated entries ({weekOf, jobId, hours}) are immutable; merged as a multiset.
* Approved weeks (``locked_weeks``) are frozen here as well as in the UI: their
  hours and adjustments come from the stored copy whatever the client sent.
* ``payAdjustments`` — union by id minus ``adjGone`` tombstones (adjustments
  are added and removed, never edited).
* ``activityLog`` — union, newest ``ACTIVITY_CAP``.
* Wage fields come from the stored copy when the caller may not see wages or
  the record says it was redacted (``_wagesHidden``), so a redacted copy saved
  back can never erase a pay rate.
* Every other field — the incoming copy (last writer wins, as before).

``redact_crew_data`` is the read side: what a caller who may not see wages
gets instead of a crew member / an approved week.

Pure functions only — no database access — so the rules are unit-testable.
"""
from __future__ import annotations

import json
from collections import Counter
from typing import Any

# Wage-bearing fields on a crew member. payroll_period docs carry the frozen
# pay of each member under `members`.
WAGE_FIELDS = ("hourlyRate", "payAdjustments", "adjGone", "externalEmployeeId")
REDACTED_FLAG = "_wagesHidden"

# Mirror the client (CRW_HOURSLOG_CAP, crwTsAddAdjustment, crwLogActivity) so
# the two never trim differently and ping-pong.
HOURSLOG_CAP = 2000
ADJ_CAP = 500
ACTIVITY_CAP = 25
GONE_CAP = 1000

_PAYROLL_SUBTYPES = frozenset({"payroll_config", "payroll_period"})


def is_crew_member(data: Any) -> bool:
    """A crew MEMBER row (not a subcontractor, not a payroll doc)."""
    if not isinstance(data, dict):
        return False
    st = data.get("subType")
    return st != "subcontractor" and st not in _PAYROLL_SUBTYPES


def _mt(entry: dict) -> float:
    try:
        return float(entry.get("_mt") or 0)
    except (TypeError, ValueError):
        return 0.0


def _dicts(value: Any) -> list[dict]:
    return [e for e in (value or []) if isinstance(e, dict)] if isinstance(value, list) else []


def _cell(entry: dict) -> str | None:
    d = entry.get("date")
    return f"{d}|{entry.get('jobId') or ''}" if d else None


def _gone(*maps: Any) -> dict[str, float]:
    """Union of tombstone maps, newest deletion per key."""
    out: dict[str, float] = {}
    for m in maps:
        if not isinstance(m, dict):
            continue
        for k, v in m.items():
            try:
                ms = float(v)
            except (TypeError, ValueError):
                continue
            if ms > out.get(str(k), float("-inf")):
                out[str(k)] = ms
    if len(out) > GONE_CAP:
        out = dict(sorted(out.items(), key=lambda kv: kv[1], reverse=True)[:GONE_CAP])
    return out


def _newest_per_cell(entries: list[dict]) -> dict[str, dict]:
    best: dict[str, dict] = {}
    for e in entries:
        c = _cell(e)
        if c is not None and (c not in best or _mt(e) >= _mt(best[c])):
            best[c] = e
    return best


def _legacy_key(e: dict) -> str:
    return json.dumps(e, sort_keys=True, default=str)


def merge_hours(incoming: Any, stored: Any, gone: dict[str, float], locked_weeks: set[str]) -> list[dict]:
    inc, sto = _dicts(incoming), _dicts(stored)
    frozen = [e for e in sto if e.get("weekOf") in locked_weeks]
    inc = [e for e in inc if e.get("weekOf") not in locked_weeks]
    sto = [e for e in sto if e.get("weekOf") not in locked_weeks]

    # Legacy week-level entries: immutable, so a multiset union loses nothing.
    legacy: list[dict] = []
    inc_l = Counter(_legacy_key(e) for e in inc if not e.get("date"))
    sto_l = Counter(_legacy_key(e) for e in sto if not e.get("date"))
    seen: Counter = Counter()
    for e in [x for x in sto if not x.get("date")] + [x for x in inc if not x.get("date")]:
        k = _legacy_key(e)
        if seen[k] < max(inc_l[k], sto_l[k]):
            seen[k] += 1
            legacy.append(e)

    inc_c, sto_c = _newest_per_cell(inc), _newest_per_cell(sto)
    dated: list[dict] = []
    for c in set(inc_c) | set(sto_c):
        i, s = inc_c.get(c), sto_c.get(c)
        win = i if s is None else s if i is None else (i if _mt(i) >= _mt(s) else s)
        if c in gone and _mt(win) <= gone[c]:
            continue
        dated.append(win)
    dated.sort(key=lambda e: (str(e.get("date")), str(e.get("jobId") or "")))

    out = frozen + legacy + dated
    if len(out) > HOURSLOG_CAP:
        # Same order as the client's crwTrimHoursLog: approved weeks first, then oldest.
        order = sorted(range(len(out)), key=lambda n: (
            0 if out[n].get("weekOf") in locked_weeks else 1,
            str(out[n].get("date") or out[n].get("weekOf") or ""), n))
        drop = set(order[:len(out) - HOURSLOG_CAP])
        out = [e for n, e in enumerate(out) if n not in drop]
    return out


def merge_adjustments(incoming: Any, stored: Any, gone: dict[str, float], locked_weeks: set[str]) -> list[dict]:
    inc, sto = _dicts(incoming), _dicts(stored)
    frozen = [a for a in sto if a.get("weekOf") in locked_weeks]
    by_id: dict[str, dict] = {}
    anon: dict[str, dict] = {}
    for a in [x for x in sto if x.get("weekOf") not in locked_weeks] + \
             [x for x in inc if x.get("weekOf") not in locked_weeks]:
        if a.get("id"):
            by_id[str(a["id"])] = a
        else:
            anon[_legacy_key(a)] = a
    live = [a for k, a in by_id.items() if k not in gone] + list(anon.values())
    out = frozen + live
    out.sort(key=lambda a: str(a.get("createdAt") or ""), reverse=True)
    return out[:ADJ_CAP]


def merge_activity(incoming: Any, stored: Any) -> list[dict]:
    merged: dict[str, dict] = {}
    for e in _dicts(stored) + _dicts(incoming):
        merged[_legacy_key(e)] = e
    out = sorted(merged.values(), key=lambda e: str(e.get("at") or ""), reverse=True)
    return out[:ACTIVITY_CAP]


def touched_weeks(incoming: dict, stored: dict | None) -> set[str]:
    """Weeks whose hours or adjustments this save would CHANGE — the only weeks
    whose approval state the server has to look up (a member's hoursLog spans
    years; fetching every approved week's frozen pay per save would not scale)."""
    sto = stored if isinstance(stored, dict) else {}
    weeks: set[str] = set()
    sto_c = _newest_per_cell(_dicts(sto.get("hoursLog")))
    for c, e in _newest_per_cell(_dicts(incoming.get("hoursLog"))).items():
        s = sto_c.get(c)
        if s is None or s.get("hours") != e.get("hours"):
            weeks.add(str(e.get("weekOf") or ""))
    sto_gone = _gone(sto.get("hoursGone"))
    for c, ms in _gone(incoming.get("hoursGone")).items():
        if c in sto_c and ms > sto_gone.get(c, float("-inf")):
            weeks.add(str(sto_c[c].get("weekOf") or ""))
    sto_legacy = {_legacy_key(e) for e in _dicts(sto.get("hoursLog")) if not e.get("date")}
    for e in _dicts(incoming.get("hoursLog")):
        if not e.get("date") and _legacy_key(e) not in sto_legacy:
            weeks.add(str(e.get("weekOf") or ""))
    sto_adj = {str(a["id"]): a for a in _dicts(sto.get("payAdjustments")) if a.get("id")}
    for a in _dicts(incoming.get("payAdjustments")):
        if a.get("id") and str(a["id"]) not in sto_adj:
            weeks.add(str(a.get("weekOf") or ""))
    sto_adj_gone = _gone(sto.get("adjGone"))
    for k, ms in _gone(incoming.get("adjGone")).items():
        if k in sto_adj and ms > sto_adj_gone.get(k, float("-inf")):
            weeks.add(str(sto_adj[k].get("weekOf") or ""))
    weeks.discard("")
    return weeks


def merge_crew_member(incoming: dict, stored: dict | None, *, can_see_wages: bool = True,
                      locked_weeks: set[str] | frozenset = frozenset()) -> dict:
    """The record to store for an incoming crew member (see module docstring).
    `stored` is the existing row's data, or None when the row is new."""
    out = dict(incoming)
    redacted = bool(out.pop(REDACTED_FLAG, False))
    wages_from_stored = redacted or not can_see_wages
    if not isinstance(stored, dict) or not is_crew_member(stored):
        if wages_from_stored:
            # A new member from someone who may not set pay: no pay fields.
            for f in WAGE_FIELDS:
                out.pop(f, None)
        return out

    locked = set(locked_weeks or ())
    gone = _gone(stored.get("hoursGone"), incoming.get("hoursGone"))
    out["hoursLog"] = merge_hours(incoming.get("hoursLog"), stored.get("hoursLog"), gone, locked)
    if gone:
        out["hoursGone"] = gone
    if "activityLog" in incoming or "activityLog" in stored:
        out["activityLog"] = merge_activity(incoming.get("activityLog"), stored.get("activityLog"))

    if wages_from_stored:
        for f in WAGE_FIELDS:
            if f in stored:
                out[f] = stored[f]
            else:
                out.pop(f, None)
    elif "payAdjustments" in incoming or "payAdjustments" in stored:
        adj_gone = _gone(stored.get("adjGone"), incoming.get("adjGone"))
        out["payAdjustments"] = merge_adjustments(incoming.get("payAdjustments"),
                                                  stored.get("payAdjustments"), adj_gone, locked)
        if adj_gone:
            out["adjGone"] = adj_gone
    return out


def keep_frozen_pay(incoming: dict, stored: dict | None) -> dict:
    """A payroll_period saved back from a redacted copy keeps the stored frozen
    pay — only while the week is still approved on both sides (approve and
    reopen rewrite `members` on purpose and clear the flag client-side)."""
    out = dict(incoming)
    if not out.pop(REDACTED_FLAG, False):
        return out
    if ("members" not in out and isinstance(stored, dict) and stored.get("members") is not None
            and stored.get("status") == "approved" and out.get("status") == "approved"):
        out["members"] = stored["members"]
    return out


def redact_crew_data(data: Any) -> Any:
    """What a caller who may not see wages receives for one crew-table row."""
    if not isinstance(data, dict):
        return data
    st = data.get("subType")
    if st == "payroll_period":
        if "members" not in data:
            return data
        out = {k: v for k, v in data.items() if k != "members"}
        out[REDACTED_FLAG] = True
        return out
    if not is_crew_member(data):
        return data          # subcontractors and the OT-rule doc carry no pay
    out = {k: v for k, v in data.items() if k not in WAGE_FIELDS}
    out[REDACTED_FLAG] = True
    return out
