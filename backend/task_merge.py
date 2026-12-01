"""
Task-level merge for Project Board lists (``project_groups``).

A list is stored as ONE JSONB row with its tasks nested inside, and the SPA
saves the whole list at once. Before this module the server simply replaced
the stored row, so:

* two teammates editing DIFFERENT tasks in the same list silently overwrote
  each other (whole-row last-write-wins), and
* the server could not tell a task deletion from "this client never saw the
  task", so it could not enforce who may delete what.

``merge_groups`` merges each incoming list with its stored copy task by task:

* a task in both copies keeps whichever edit is newer (``_mt``, the client's
  per-task modification time in ms; an incoming task WITHOUT ``_mt`` comes
  from an older client build and wins, preserving the previous behaviour);
* a task only in the stored copy is kept unless the incoming list names it in
  ``_del`` (explicit deletions). A deletion is allowed for a lead, for the
  task's creator, or when the task moved to another list in the same save;
  otherwise the task is kept and reported back in ``denied``;
* ``createdBy`` (task and list) is server-owned: stamped with the caller on
  creation and never taken from the client afterwards, so it can't be forged;
* ``_gone`` remembers recently deleted task ids (id → deletion time). A stale
  copy of a deleted task is dropped; a task whose ``_mt`` is newer than its
  deletion (Undo, or an edit made after the delete) is restored.

An incoming list with no ``_del`` key (an older client build) can't say which
omissions are deletions, so every omitted task counts as one — but the SAME
delete rule applies: a non-lead's omission of a task they didn't create is
refused and the task kept. (The first version skipped the rule here; since the
server can't tell an old client from a request that simply leaves ``_del`` out,
that was a permanent bypass, not a transitional one.)

Pure functions only — no database access — so the rules are unit-testable.
"""
from __future__ import annotations

import time
from typing import Any

GONE_CAP = 500  # remembered deletions per list


def _mt(task: dict) -> float | None:
    v = task.get("_mt")
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _tasks(group: dict | None) -> list[dict]:
    if not isinstance(group, dict):
        return []
    return [t for t in (group.get("tasks") or []) if isinstance(t, dict) and t.get("id") is not None]


def merge_groups(
    incoming: list[dict],
    stored_by_id: dict[str, dict],
    stored_owner_by_id: dict[str, str],
    caller: str,
    is_lead: bool,
    now_ms: float | None = None,
) -> tuple[list[dict], list[dict]]:
    """Merge every incoming list with its stored copy.

    Returns ``(merged_lists, denied)`` where ``denied`` is a list of
    ``{"group": gid, "task": tid}`` deletions the caller wasn't allowed to make.
    """
    now = now_ms if now_ms is not None else time.time() * 1000.0

    # Ids deleted from one list and present in another list of the SAME save
    # are moves, not deletions (moving is an edit anyone may make).
    present: dict[str, str] = {}
    for g in incoming:
        if isinstance(g, dict):
            for t in _tasks(g):
                present[str(t["id"])] = str(g.get("id"))
    creator_of: dict[str, Any] = {}
    known_ids: set[str] = set()   # every task id that already exists server-side
    for sg in stored_by_id.values():
        for t in _tasks(sg):
            known_ids.add(str(t["id"]))
            if t.get("createdBy"):
                creator_of[str(t["id"])] = t["createdBy"]

    merged: list[dict] = []
    denied: list[dict] = []
    for g in incoming:
        if not isinstance(g, dict):
            merged.append(g)
            continue
        gid = str(g.get("id"))
        stored = stored_by_id.get(gid)
        out = {k: v for k, v in g.items() if k not in ("_del", "_gone")}
        legacy_client = "_del" not in g
        deleted = {str(x) for x in (g.get("_del") or []) if x is not None}

        # list creator — server-owned
        if stored is not None:
            out["createdBy"] = stored.get("createdBy") or stored_owner_by_id.get(gid) or caller
        else:
            out["createdBy"] = caller

        gone: dict[str, float] = {}
        if stored is not None and isinstance(stored.get("_gone"), dict):
            for k, v in stored["_gone"].items():
                try:
                    gone[str(k)] = float(v)
                except (TypeError, ValueError):
                    continue

        st_tasks = _tasks(stored)
        st_by = {str(t["id"]): t for t in st_tasks}
        in_ids: set[str] = set()
        tasks_out: list[dict] = []

        for t in _tasks(g):
            tid = str(t["id"])
            in_ids.add(tid)
            t = dict(t)
            s = st_by.get(tid)
            if s is not None:
                if s.get("createdBy"):
                    t["createdBy"] = s["createdBy"]
                else:
                    t.pop("createdBy", None)
                smt, imt = _mt(s), _mt(t)
                if imt is not None and smt is not None and smt > imt:
                    t = dict(s)  # a teammate's newer edit to this task wins
            else:
                if tid in gone:
                    imt = _mt(t)
                    if imt is None or imt <= gone[tid]:
                        continue  # stale copy of a deleted task — don't resurrect
                    gone.pop(tid, None)  # restored (Undo / edit after delete)
                if tid in creator_of:
                    t["createdBy"] = creator_of[tid]   # moved in from another list
                elif tid in known_ids:
                    # Moved in, and created before creators were recorded: it
                    # stays nobody's (lead-only delete) — moving must never make
                    # the mover its creator, or move-then-delete bypasses the rule.
                    t.pop("createdBy", None)
                else:
                    t["createdBy"] = caller
            tasks_out.append(t)

        if not legacy_client:
            for s in st_tasks:
                tid = str(s["id"])
                if tid in in_ids:
                    continue
                if tid in deleted:
                    moved = present.get(tid) not in (None, gid)
                    if moved or is_lead or (s.get("createdBy") and s.get("createdBy") == caller):
                        if not moved:
                            gone[tid] = now
                        continue
                    denied.append({"group": gid, "task": tid})
                tasks_out.append(s)  # not deleted by this caller, or not theirs to delete
        else:
            for s in st_tasks:
                tid = str(s["id"])
                if tid in in_ids:
                    continue
                moved = present.get(tid) not in (None, gid)
                if moved or is_lead or (s.get("createdBy") and s.get("createdBy") == caller):
                    if not moved:
                        gone[tid] = now
                    continue
                denied.append({"group": gid, "task": tid})
                tasks_out.append(s)

        out["tasks"] = tasks_out
        if gone:
            keep = sorted(gone.items(), key=lambda kv: kv[1])[-GONE_CAP:]
            out["_gone"] = {k: v for k, v in keep}
        merged.append(out)
    return merged, denied
