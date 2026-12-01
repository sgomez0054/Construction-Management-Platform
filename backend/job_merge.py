"""
Job saves never undo work this device did not see (2026-11-27).

A job is one JSONB record holding most of a project: phases, milestones,
inspections, punch items, daily logs, note cards, time entries, budget lines.
The app saves it whole, and before this module the server stored whatever it
was sent. A job open in a workspace keeps this device's copy through every
refresh, so the next edit there sent a copy as old as the visit and removed
what another device (the same person's phone, a teammate) had added meanwhile.

The app now says what THIS device changed against its last synced copy, in a
wire-only ``_jobDiff`` (``_jobDiffOf`` in dashboard.html, never on the record,
the baseline or the device copy):

    {"v": 1,
     "keys": [top-level keys changed or removed here],
     "rows": {"phases": {"add": [ids], "set": [ids], "del": [ids]}, ...}}

``merge_job`` starts from the STORED job and applies only that:

* a key in ``keys`` takes the incoming value (or is removed when the incoming
  copy no longer has it); every other key keeps the stored value;
* a row list in ``rows`` keeps the stored rows, drops the rows named in
  ``del``, takes the incoming row for the ids in ``add`` and ``set`` (a row
  edited here and deleted elsewhere comes back: an edit is never lost), and
  keeps rows added elsewhere where they stood;
* a row list named in neither keeps the stored list.

No ``_jobDiff``, an unreadable one, or no stored job (a new job, an older page)
stores the incoming copy exactly as before. ``id`` always comes from the
incoming copy. Pure functions only, no database access.
"""
from __future__ import annotations

import copy
import json
from typing import Any

WIRE_KEY = "_jobDiff"

# Lists of rows with ids that more than one screen or device writes. The page's
# JOB_ROW_LISTS must be the same list (test_job_merge.py).
ROW_LISTS = (
    "phases", "milestones", "inspections", "punchItems", "dailyLogs",
    "notesList", "lineItems", "timeEntries", "changeOrders",
)

_MAX_IDS = 5000
_MAX_KEYS = 400
# Above these the job is stored as sent, as before this module (security
# review, 2026-11-27): a stored list this long is not merged row by row, and a
# merge may never grow a job past what one save could carry.
MAX_STORED_ROWS = 5000
MAX_RECORD_CHARS = 500_000


def _id_list(v: Any) -> list[str] | None:
    if v is None:
        return []
    if not isinstance(v, list) or len(v) > _MAX_IDS:
        return None
    out = []
    for x in v:
        if not isinstance(x, str) or not x or len(x) > 200:
            return None
        out.append(x)
    return out


def read_diff(raw: Any) -> dict | None:
    """The diff as sent, checked; None when it cannot be trusted."""
    if not isinstance(raw, dict) or raw.get("v") != 1:
        return None
    keys = _id_list(raw.get("keys"))
    if keys is None or len(keys) > _MAX_KEYS:
        return None
    rows_raw = raw.get("rows") or {}
    if not isinstance(rows_raw, dict):
        return None
    rows: dict[str, dict[str, list[str]]] = {}
    for name, spec in rows_raw.items():
        if name not in ROW_LISTS or not isinstance(spec, dict):
            return None
        one = {}
        for part in ("add", "set", "del"):
            ids = _id_list(spec.get(part))
            if ids is None:
                return None
            one[part] = ids
        rows[name] = one
    if any(k in rows for k in keys):
        return None   # a list is either whole or by rows, never both
    return {"keys": keys, "rows": rows}


def _by_id(rows: Any) -> tuple[list[dict], dict[str, dict]] | None:
    """The rows and their ids, or None when ids are missing or repeated."""
    if rows is None:
        return [], {}
    if not isinstance(rows, list):
        return None
    out, ids = [], {}
    for r in rows:
        if not isinstance(r, dict):
            return None
        rid = r.get("id")
        if not isinstance(rid, str) or not rid or rid in ids:
            return None
        ids[rid] = r
        out.append(r)
    return out, ids


def _merge_rows(stored: Any, incoming: Any, spec: dict) -> Any:
    s = _by_id(stored)
    i = _by_id(incoming)
    if i is None:
        return copy.deepcopy(incoming)       # cannot be merged by row: as sent
    if s is None:
        return copy.deepcopy(incoming)
    s_rows, s_ids = s
    i_rows, i_ids = i
    if len(s_rows) > MAX_STORED_ROWS:
        return copy.deepcopy(incoming)
    gone = set(spec["del"])
    mine = set(spec["add"]) | set(spec["set"])
    # Backbone: the incoming order. A row this device added or changed is taken
    # as sent; a row it left alone takes the stored version, or is dropped when
    # the stored copy no longer has it (deleted elsewhere).
    out: list[dict] = []
    placed: set[str] = set()
    for r in i_rows:
        rid = r["id"]
        if rid in gone:
            continue
        if rid in mine:
            out.append(copy.deepcopy(r))
        elif rid in s_ids:
            out.append(copy.deepcopy(s_ids[rid]))
        else:
            continue
        placed.add(rid)
    # Rows only the stored copy has, and this device did not delete: added
    # elsewhere. Each goes right after the nearest stored row before it that is
    # placed (or first, when none is). One pass over each list.
    after: dict[Any, list[dict]] = {}
    anchor = None
    for r in s_rows:
        rid = r["id"]
        if rid in placed:
            anchor = rid
            continue
        if rid in gone:
            continue
        after.setdefault(anchor, []).append(copy.deepcopy(r))
    if not after:
        return out
    merged: list[dict] = list(after.get(None, []))
    for r in out:
        merged.append(r)
        merged.extend(after.get(r.get("id"), []))
    return merged


def merge_job(incoming: dict, stored: dict | None) -> tuple[dict, bool]:
    """(record to store, whether the stored copy added anything to what was sent).

    The wire-only key is never stored.
    """
    if not isinstance(incoming, dict):
        return incoming, False
    rec = dict(incoming)
    raw = rec.pop(WIRE_KEY, None)
    diff = read_diff(raw)
    if diff is None or not isinstance(stored, dict) or not stored:
        return rec, False
    out = copy.deepcopy(stored)
    out.pop(WIRE_KEY, None)
    for k in diff["keys"]:
        if k in rec:
            out[k] = copy.deepcopy(rec[k])
        else:
            out.pop(k, None)
    for name, spec in diff["rows"].items():
        merged = _merge_rows(stored.get(name), rec.get(name), spec)
        if merged is None:
            out.pop(name, None)
        else:
            out[name] = merged
    out["id"] = rec.get("id", out.get("id"))
    try:
        too_big = len(json.dumps(out, default=str)) > MAX_RECORD_CHARS
    except (TypeError, ValueError):
        too_big = True
    if too_big:
        return rec, False
    return out, out != rec
