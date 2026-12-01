"""

"""

import copy
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import job_merge  # noqa: E402
from job_merge import merge_job, read_diff, ROW_LISTS  # noqa: E402
from test_auth_refresh_rules import _fn  # noqa: E402
from page_helpers import DASHBOARD as _REPO_DASHBOARD, _extract  # noqa: E402

DASHBOARD = Path(os.environ.get("CMP_DASHBOARD") or _REPO_DASHBOARD)
NODE = shutil.which("node")


@pytest.fixture(scope="module")
def page_text():
    return DASHBOARD.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def page_js(page_text):
    lines = page_text.split("\n")
    parts = [_extract(lines, "_JOB_DIFF_MAX_CHARS", "var"), _extract(lines, "JOB_ROW_LISTS", "var")]
    for name in ("_jobRowsById", "_jobDiffOf", "_jobWirePayload"):
        parts.append(_fn(lines, name))
    return "\n".join(parts)


def _node(page_js, body):
    if not NODE:
        pytest.skip("node not installed")
    src = page_js + "\nvar _syncSnapshot = { jobs: {} };\n" + body
    out = subprocess.run([NODE, "-e", src], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def _diff(page_js, base, rec):
    return _node(page_js, "console.log(JSON.stringify(_jobDiffOf(%s, %s)));" % (json.dumps(json.dumps(base)), json.dumps(rec)))


def job(**over):
    j = {
        "id": "j1", "jobNum": 101, "title": "Kitchen", "status": "upcoming",
        "phases": [{"id": "p1", "name": "Demo", "startDate": "2026-12-01"},
                   {"id": "p2", "name": "Framing", "startDate": "2026-12-03"}],
        "milestones": [], "inspections": [], "punchItems": [], "dailyLogs": [],
        "notesList": [], "lineItems": [{"id": "l1", "name": "Labor", "qty": 1, "unitPrice": 100}],
        "schedule": {"startDate": "2026-12-01"},
    }
    j.update(over)
    return j


# ── The lists the page and the server know are the same ─────────────────────

def test_row_lists_are_the_same_on_both_sides(page_js):
    got = _node(page_js, "console.log(JSON.stringify(JOB_ROW_LISTS));")
    assert tuple(got) == ROW_LISTS


# ── The server half ──────────────────────────────────────────────────────────

def test_no_diff_stores_the_copy_as_sent():
    rec = job(title="New")
    out, more = merge_job(dict(rec), job(phases=[]))
    assert out == rec and more is False


def test_no_stored_job_stores_the_copy_as_sent_without_the_wire_field():
    rec = dict(job(), _jobDiff={"v": 1, "keys": ["title"], "rows": {}})
    out, more = merge_job(rec, None)
    assert "_jobDiff" not in out and out["title"] == "Kitchen" and more is False


@pytest.mark.parametrize("bad", [
    "x", {"v": 2, "keys": []}, {"v": 1, "keys": "title"}, {"v": 1, "keys": [3]},
    {"v": 1, "keys": [], "rows": {"budget": {"add": []}}},
    {"v": 1, "keys": ["phases"], "rows": {"phases": {"add": [], "set": [], "del": []}}},
    {"v": 1, "keys": [], "rows": {"phases": {"add": "p1"}}},
])
def test_an_unreadable_diff_is_ignored_and_the_copy_stored_as_sent(bad):
    rec = dict(job(title="Mine"), _jobDiff=bad)
    out, more = merge_job(rec, job(phases=[]))
    assert out == job(title="Mine") and more is False


def test_a_key_this_device_did_not_change_keeps_the_stored_value():
    stored = job(title="Teammate's title", internalNotes="call first")
    rec = dict(job(status="in-progress"), _jobDiff={"v": 1, "keys": ["status"], "rows": {}})
    out, more = merge_job(rec, stored)
    assert out["status"] == "in-progress"
    assert out["title"] == "Teammate's title" and out["internalNotes"] == "call first"
    assert more is True and "_jobDiff" not in out


def test_a_removed_key_is_removed():
    stored = job(salesperson="Sam")
    rec = dict(job(), _jobDiff={"v": 1, "keys": ["salesperson"], "rows": {}})
    out, _ = merge_job(rec, stored)
    assert "salesperson" not in out


def test_rows_added_elsewhere_survive_and_keep_their_place():
    stored = job(phases=[{"id": "p1", "name": "Demo"}, {"id": "pX", "name": "Plumbing rough-in"},
                         {"id": "p2", "name": "Framing"}])
    rec = dict(job(phases=[{"id": "p1", "name": "Demo"}, {"id": "p2", "name": "Framing (2 days)"}]),
               _jobDiff={"v": 1, "keys": [], "rows": {"phases": {"add": [], "set": ["p2"], "del": []}}})
    out, more = merge_job(rec, stored)
    assert [p["id"] for p in out["phases"]] == ["p1", "pX", "p2"]
    assert out["phases"][2]["name"] == "Framing (2 days)" and more is True


def test_a_row_deleted_here_is_deleted_and_one_edited_elsewhere_keeps_that_edit():
    stored = job(phases=[{"id": "p1", "name": "Demo (teammate)"}, {"id": "p2", "name": "Framing"}])
    rec = dict(job(phases=[{"id": "p1", "name": "Demo"}]),
               _jobDiff={"v": 1, "keys": [], "rows": {"phases": {"add": [], "set": [], "del": ["p2"]}}})
    out, _ = merge_job(rec, stored)
    assert out["phases"] == [{"id": "p1", "name": "Demo (teammate)"}]


def test_a_row_deleted_elsewhere_and_left_alone_here_stays_deleted():
    stored = job(phases=[{"id": "p1", "name": "Demo"}])
    rec = dict(job(), _jobDiff={"v": 1, "keys": ["title"], "rows": {}})
    out, _ = merge_job(rec, stored)
    assert [p["id"] for p in out["phases"]] == ["p1"]


def test_a_row_edited_here_and_deleted_elsewhere_comes_back():
    stored = job(phases=[{"id": "p1", "name": "Demo"}])
    rec = dict(job(phases=[{"id": "p1", "name": "Demo"}, {"id": "p2", "name": "Framing (edited)"}]),
               _jobDiff={"v": 1, "keys": [], "rows": {"phases": {"add": [], "set": ["p2"], "del": []}}})
    out, _ = merge_job(rec, stored)
    assert [p["id"] for p in out["phases"]] == ["p1", "p2"]


def test_a_list_this_device_did_not_touch_keeps_the_stored_list():
    stored = job(inspections=[{"id": "i1", "type": "framing"}])
    rec = dict(job(inspections=[]), _jobDiff={"v": 1, "keys": ["title"], "rows": {}})
    out, _ = merge_job(rec, stored)
    assert out["inspections"] == [{"id": "i1", "type": "framing"}]


def test_rows_without_ids_on_the_incoming_side_are_taken_as_sent():
    stored = job(lineItems=[{"id": "l1"}, {"id": "l2"}])
    rec = dict(job(lineItems=[{"name": "no id"}]),
               _jobDiff={"v": 1, "keys": [], "rows": {"lineItems": {"add": [], "set": [], "del": ["l1"]}}})
    out, _ = merge_job(rec, stored)
    assert out["lineItems"] == [{"name": "no id"}]


def test_the_incoming_id_always_wins():
    out, _ = merge_job(dict(job(), _jobDiff={"v": 1, "keys": [], "rows": {}}), dict(job(), id="other"))
    assert out["id"] == "j1"


def test_merge_never_changes_its_inputs():
    stored = job(phases=[{"id": "pX", "name": "x"}])
    rec = dict(job(), _jobDiff={"v": 1, "keys": [], "rows": {"phases": {"add": ["p1"], "set": [], "del": []}}})
    s0, r0 = copy.deepcopy(stored), copy.deepcopy(rec)
    merge_job(rec, stored)
    assert stored == s0 and rec == r0


def test_a_stored_list_past_the_ceiling_is_not_merged_row_by_row():
    stored = job(punchItems=[{"id": "u%d" % i} for i in range(job_merge.MAX_STORED_ROWS + 1)])
    rec = dict(job(punchItems=[{"id": "u0", "status": "done"}]),
               _jobDiff={"v": 1, "keys": [], "rows": {"punchItems": {"add": [], "set": ["u0"], "del": []}}})
    out, _ = merge_job(rec, stored)
    assert out["punchItems"] == [{"id": "u0", "status": "done"}]    # as sent, as before


def test_a_merge_never_grows_a_job_past_what_one_save_carries():
    stored = job(notes="x" * job_merge.MAX_RECORD_CHARS)
    rec = dict(job(title="t"), _jobDiff={"v": 1, "keys": ["title"], "rows": {}})
    out, more = merge_job(rec, stored)
    assert out == job(title="t") and more is False


def test_the_merge_is_one_pass(monkeypatch):
    import time
    stored = job(phases=[{"id": "p%d" % i} for i in range(job_merge.MAX_STORED_ROWS)])
    rec = dict(job(phases=[]), _jobDiff={"v": 1, "keys": [], "rows": {"phases": {"add": [], "set": [], "del": []}}})
    t = time.time()
    out, _ = merge_job(rec, stored)
    assert len(out["phases"]) == job_merge.MAX_STORED_ROWS and time.time() - t < 0.5


def test_read_diff_bounds():
    assert read_diff({"v": 1, "keys": ["k"] * (job_merge._MAX_KEYS + 1)}) is None
    assert read_diff({"v": 1, "keys": [], "rows": {"phases": {"add": ["x"] * (job_merge._MAX_IDS + 1)}}}) is None


# ── The page half ────────────────────────────────────────────────────────────

def test_no_base_means_no_diff(page_js):
    assert _node(page_js, "console.log(JSON.stringify(_jobDiffOf(undefined, {id:'j1'})));") is None
    assert _node(page_js, "console.log(JSON.stringify(_jobDiffOf('{\"id\":\"other\"}', {id:'j1'})));") is None
    assert _node(page_js, "console.log(JSON.stringify(_jobDiffOf('not json', {id:'j1'})));") is None


def test_unchanged_is_an_empty_diff(page_js):
    assert _diff(page_js, job(), job()) == {"v": 1, "keys": [], "rows": {}}


def test_changed_and_removed_keys(page_js):
    base = job(salesperson="Sam")
    d = _diff(page_js, base, job(title="Kitchen remodel"))
    assert sorted(d["keys"]) == ["salesperson", "title"] and d["rows"] == {}


def test_rows_added_changed_and_removed(page_js):
    base = job()
    rec = job(phases=[{"id": "p2", "name": "Framing!", "startDate": "2026-12-03"}, {"id": "p3", "name": "Drywall"}])
    d = _diff(page_js, base, rec)
    assert d["rows"] == {"phases": {"add": ["p3"], "set": ["p2"], "del": ["p1"]}} and d["keys"] == []


def test_only_the_order_changed_sends_the_list_whole(page_js):
    base = job()
    rec = job(phases=list(reversed(job()["phases"])))
    d = _diff(page_js, base, rec)
    assert d["keys"] == ["phases"] and d["rows"] == {}


def test_a_list_with_a_row_without_an_id_is_sent_whole(page_js):
    d = _diff(page_js, job(), job(lineItems=[{"name": "no id"}]))
    assert d["keys"] == ["lineItems"]


def test_the_wire_payload_adds_the_diff_only_where_there_is_a_base(page_js):
    got = _node(page_js, """
_syncSnapshot.jobs.j1 = JSON.stringify({id:'j1', title:'A', phases:[]});
var p = { jobs: [{id:'j1', title:'B', phases:[]}, {id:'j2', title:'new'}], invoices: [] };
var w = _jobWirePayload(p);
console.log(JSON.stringify({ wire: w.jobs, same: w === p, orig: p.jobs }));
""")
    assert got["wire"][0]["_jobDiff"] == {"v": 1, "keys": ["title"], "rows": {}}
    assert "_jobDiff" not in got["wire"][1]
    assert got["same"] is False and "_jobDiff" not in got["orig"][0]   # never on the record itself


def test_a_long_change_list_is_left_off_and_the_job_sent_as_is(page_js):
    got = _node(page_js, """
var rows = []; for (var i = 0; i < 1200; i++) rows.push({ id: 'row-' + i, n: i });
_syncSnapshot.jobs.j1 = JSON.stringify({ id: 'j1', punchItems: [] });
var w = _jobWirePayload({ jobs: [{ id: 'j1', punchItems: rows }] });
console.log(JSON.stringify({ has: '_jobDiff' in w.jobs[0] }));
""")
    assert got == {"has": False}


def test_a_carried_job_is_resent_without_a_baseline(page_text):
    i = page_text.find("function _noteServerList(")
    body = page_text[i:page_text.find("\n}\n", i)]
    assert "else if (entity === 'jobs') delete _syncSnapshot[entity][id];" in body


# ── Both halves together: the scenario this ship exists for ──────────────────

def _round_trip(page_js, base, sent, stored):
    d = _diff(page_js, base, sent)
    return merge_job(dict(sent, _jobDiff=d), stored)


def test_two_people_editing_different_phases_both_keep_their_edit(page_js):
    base = job()
    stored = job(phases=[{"id": "p1", "name": "Demo (A)", "startDate": "2026-12-01"},
                         {"id": "p2", "name": "Framing", "startDate": "2026-12-03"}])
    sent = job(phases=[{"id": "p1", "name": "Demo", "startDate": "2026-12-01"},
                       {"id": "p2", "name": "Framing (B)", "startDate": "2026-12-03"}])
    out, _ = _round_trip(page_js, base, sent, stored)
    assert [p["name"] for p in out["phases"]] == ["Demo (A)", "Framing (B)"]


def test_a_deliberate_delete_still_deletes(page_js):
    base = job()
    stored = job()
    sent = job(phases=[job()["phases"][0]])
    out, more = _round_trip(page_js, base, sent, stored)
    assert [p["id"] for p in out["phases"]] == ["p1"] and more is False


def test_the_same_edit_when_nothing_changed_elsewhere_is_stored_exactly_as_sent(page_js):
    base = job()
    sent = job(title="Kitchen remodel", phases=job()["phases"] + [{"id": "p3", "name": "Paint"}])
    out, more = _round_trip(page_js, base, sent, job())
    assert out == sent and more is False


# ── The page is wired to it ──────────────────────────────────────────────────

def test_bgsync_sends_the_diff_and_takes_the_merged_copy(page_text):
    assert "var _wire = _jobWirePayload(_invWirePayload(payload));" in page_text
    assert page_text.count("_jobTakeMerged(") >= 3   # definition + both answers
    assert "_rtTakeMergedJobs = function(list, sent, rejected)" in page_text


def test_the_open_workspace_is_never_changed_under_the_person(page_text):
    body = page_text[page_text.find("_rtTakeMergedJobs = function"):]
    body = body[:body.find("\n  };")]
    assert "if (id === protectedId)" in body and "_pendingWsUpdate[id] = prepared" in body
    assert "_dirtyIds.jobs.has(id)" in body   # edited again since: left alone


def test_refresh_waits_for_this_devices_unsent_work(page_text):
    i = page_text.find("pill.querySelector('button').onclick")
    assert "rt_job_refresh_wait" in page_text[i:i + 700]


def test_new_strings_are_in_both_languages(page_text):
    for key in ("rt_job_merged", "rt_job_refresh_wait"):
        assert page_text.count(key + ":") == 2, key
