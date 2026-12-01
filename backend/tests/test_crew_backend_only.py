"""

Crew rows carry pay (rates, adjustments, employee ids) and payroll rows carry
frozen pay. The backend withholds pay from everyone but the owner and Ops and
keeps approved weeks frozen; the database API would let a signed-in user go
around all of that on any row they created. So RLS stays on and forced with no
policy at all, and nothing in the app reads crew through the database API.
These tests keep the SQL files and the pages that way. The live database is
changed by hand (the apply file below).
CI runs plain `pytest -q` from backend/, so this file needs nothing on the path.
"""
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def _code(sql: str) -> str:
    return "\n".join(line.split("--", 1)[0] for line in sql.split("\n"))


def test_crew_is_not_in_the_org_aware_loop():
    rls = (REPO / "supabase" / "rls.sql").read_text(encoding="utf-8")
    loop = rls[rls.index("'project_groups', 'tasks', 'requests', 'invoices', 'jobs',"):]
    loop = _code(loop[:loop.index("] LOOP")])
    assert "'crew'" not in loop and "'expenses'" in loop


def test_rls_stays_on_and_forced_for_crew():
    rls = (REPO / "supabase" / "rls.sql").read_text(encoding="utf-8")
    first = rls[:rls.index("FORCE ROW LEVEL SECURITY")]
    assert "'crew'" in first                                  # in the enable-and-force loop


