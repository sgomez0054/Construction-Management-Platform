"""Which record a stored file belongs to (2026-11-20, run

The file routes (job photos, project documents, record attachments, punch
files, expense receipts, quote files, request files) used to check only that a
path started with the caller's company prefix. A member who may not change a
job could still upload into it or delete its files by calling the routes
directly. The record a path belongs to is the id segment the upload route put
there; this module reads it back, strictly, so main._file_gate can ask the same
question /api/sync asks: may this person change (or view) that record?

Pure: no database, no storage. A path that is not exactly a shape the upload
routes build is None, and the route refuses it before any storage call.
"""

from __future__ import annotations

import re
from typing import Optional

_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")

# segment -> how the upload route builds the path (parts counted after split("/"),
# the company prefix included), where the record id is, and what it belongs to.
#   job-photos         {P}/job-photos/{job}/{photo}/{name}                    5
#   project-doc-files  {P}/project-doc-files/{job}/{doc}/{file}/{name}        6
#   punch-files        {P}/punch-files/{job}/{item}/{file}/{name}             6
#   record-files       {P}/record-files/{kind}/{record}/{file}/{name}         6
#   expense-receipts   {P}/expense-receipts/{expense}/{file}/{name}           5
#                      {P}/expense-receipts/{expense}/{name}  (older)         4
#   quote-files        {P}/quote-files/{quote}/{kind}/{file}/{name}           6
#   request-files      {P}/request-files/{request}/{kind}/{file}/{name}       6
SPECS: dict[str, dict] = {
    "job-photos":        {"counts": (5,), "key": 2, "table": "jobs"},
    "project-doc-files": {"counts": (6,), "key": 2, "table": "jobs"},
    "punch-files":       {"counts": (6,), "key": 2, "table": "jobs"},
    # A board task has no permission domain: /api/sync lets every member change
    # every task, so its files need only the prefix and the shape (table None).
    "record-files":      {"counts": (6,), "key": 3, "kind_at": 2,
                          "kinds": {"job": "jobs", "invoice": "invoices", "task": None}},
    "expense-receipts":  {"counts": (4, 5), "key": 2, "table": "expenses"},
    "quote-files":       {"counts": (6,), "key": 2, "kind_at": 3,
                          "kinds": {"attachments": "quotes", "images": "quotes"}},
    "request-files":     {"counts": (6,), "key": 2, "kind_at": 3,
                          "kinds": {"images": "requests", "notes": "requests"}},
}


def table_for_kind(segment: str, kind: str) -> Optional[str]:
    """The table an upload body's `kind` belongs to (record files)."""
    return SPECS[segment]["kinds"].get(kind)


def _name_ok(name: str) -> bool:
    # The file name is whatever the upload route's own sanitizer left (each
    # route has its own); only what could change which object is meant is
    # refused. No length test: a route may cut a name to 255 and then add an
    # extension, and the request models already cap the whole path at 512.
    return bool(name) and name not in (".", "..") and "\\" not in name and "\x00" not in name


def parse(path: str, prefix: str, segment: str) -> Optional[dict]:
    """{"table": <table or None>, "record_id": <id>} for a path of exactly the
    shape the upload route builds under this caller's prefix, else None."""
    spec = SPECS.get(segment)
    if spec is None or not isinstance(path, str) or not isinstance(prefix, str) or not prefix:
        return None
    parts = path.split("/")
    if len(parts) not in spec["counts"] or parts[0] != prefix or parts[1] != segment:
        return None
    if not _name_ok(parts[-1]):
        return None
    kind_at = spec.get("kind_at")
    for i in range(2, len(parts) - 1):
        if i == kind_at:
            continue
        if not _ID.match(parts[i]):
            return None
    if kind_at is not None:
        kind = parts[kind_at]
        if kind not in spec["kinds"]:
            return None
        table = spec["kinds"][kind]
    else:
        table = spec["table"]
    return {"table": table, "record_id": parts[spec["key"]]}
