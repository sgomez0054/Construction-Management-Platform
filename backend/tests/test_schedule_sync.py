"""

The helpers that link a phase to its Project Board task and move a phase with
it are pure top-level functions in dashboard.html (sch*, on top of the bs* and
ctl* date helpers). These tests pull the REAL functions out of the page and run
them in node under TZ=America/Los_Angeles, across the November clock change.

Page checks pin the wiring: every calendar drag goes through calMoveTask, which
refuses a phase's task to someone without jobs.edit before anything moves; the
phase delete offers to remove the task and only removes the one the phase
points at; the Schedule tab checks jobs.edit before touching a phase; phase
status labels are resolved when drawn; the tab has no English left; and every
new key exists in English and Spanish.
"""

import datetime
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

ROOT = Path(__file__).resolve().parents[2]
# SY_DASHBOARD points the checks at another copy (fault injection, repo rule).
DASHBOARD = Path(os.environ.get("SY_DASHBOARD") or (ROOT / "dashboard.html"))

FUNCTIONS = [
    "bsYmdMs", "bsMsYmd", "bsAddDays", "bsWeekday", "bsDaysBetween", "bsHolidays", "bsIsWorkday",
    "bsWorkdays", "ctlIsYmd", "ctlCountWorkdays", "ctlWorkOpts",
    "schTaskForPhase", "schPhaseForTask", "schShiftYmd", "schMovedPhaseDates",
]
VARS = ["CTL_WEEKS"]


def _extract(lines, name, kind):
    prefix = f"{kind} {name}" + ("(" if kind == "function" else " =")
    for i, line in enumerate(lines):
        if not line.startswith(prefix):
            continue
        if line.count("{") == line.count("}") and line.count("[") == line.count("]"):
            return line
        for j in range(i + 1, len(lines)):
            if lines[j] in ("}", "};", "];"):
                return "\n".join(lines[i:j + 1])
        break
    raise AssertionError(f"{kind} {name} not found at column 0 in dashboard.html")


@pytest.fixture(scope="module")
def page():
    return DASHBOARD.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def source(page):
    lines = page.split("\n")
    return "\n".join([_extract(lines, n, "var") for n in VARS] +
                     [_extract(lines, n, "function") for n in FUNCTIONS])


@pytest.fixture(scope="module")
def node():
    path = shutil.which("node")
    if path:
        return path
    if os.environ.get("CI"):
        pytest.fail("node is required on CI: these are the only tests of a phase moving with its task")
    pytest.skip("node not installed")


# A Monday two weeks before the November 2026 clock change (Nov 1), found here
# rather than typed, so the expectations below cannot carry a wrong weekday.
MON = datetime.date(2026, 10, 19)


def _d(n):
    return (MON + datetime.timedelta(days=n)).isoformat()


NODE_CHECKS = r"""
var R = {};
var MON = %(mon)s;
function d(n) { return bsAddDays(MON, n); }
R.shift = [schShiftYmd(d(12), 3), schShiftYmd(d(12), -14), schShiftYmd('', 2), schShiftYmd(null, 2), schShiftYmd('soon', 2)];
// Mon..Fri, 5 workdays, no stored week: inferred Mon-Fri.
var ph = { startDate: d(0), endDate: d(4), workdays: 5 };
R.plus1 = schMovedPhaseDates(ph, 1);
R.plus7 = schMovedPhaseDates(ph, 7);
R.across = schMovedPhaseDates({ startDate: d(11), endDate: d(15), workdays: 5 }, 2);
R.minus3 = schMovedPhaseDates(ph, -3);
// A stored work week with Saturdays.
R.sat = schMovedPhaseDates({ startDate: d(0), endDate: d(5), workdays: 6, plan: { week: { sat: true, hol: false } } }, 1);
R.noWd = schMovedPhaseDates({ startDate: d(0), endDate: d(2) }, 1);
R.noDates = schMovedPhaseDates({ startDate: '', endDate: '', workdays: 3 }, 4);
R.startOnly = schMovedPhaseDates({ startDate: d(0), endDate: '' }, 2);
R.unchanged = JSON.stringify(ph);
var groups = [{ id: 'g1', tasks: [{ id: 'tA', phaseId: 'p1' }] },
              { id: 'g2', tasks: [{ id: 'tB', phaseId: 'p2' }, { id: 'tB2', phaseId: 'p2' }] }];
var hitB = schTaskForPhase({ id: 'p2', calTaskId: 'tB' }, groups);
R.taskFor = [hitB && hitB.task.id, hitB && hitB.group.id,
             schTaskForPhase({ id: 'p9', calTaskId: 'gone' }, groups),
             schTaskForPhase({ id: 'p1' }, groups),
             schTaskForPhase(null, groups)];
var jobs = [{ id: 'j1', phases: [{ id: 'p1', calTaskId: 'tA' }] },
            { id: 'j2', phases: [{ id: 'p2', calTaskId: 'tB' }, { id: 'p3' }] },
            { id: 'j3' }];
var hit = schPhaseForTask('tB', jobs);
R.phaseFor = [hit && hit.job.id, hit && hit.phase.id,
              schPhaseForTask('tB2', jobs),
              schPhaseForTask('', jobs),
              schPhaseForTask('tZ', jobs)];
process.stdout.write(JSON.stringify(R));
"""


def _run(node, source, tz):
    script = source + "\n" + NODE_CHECKS % {"mon": json.dumps(MON.isoformat())}
    out = subprocess.run([node, "-e", script], capture_output=True, text=True,
                         env={**os.environ, "TZ": tz}, timeout=60)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@pytest.fixture(scope="module")
def la(node, source):
    return _run(node, source, "America/Los_Angeles")


class TestMovingAPhase:
    def test_day_strings_shift_by_whole_days(self, la):
        # d(12) + 3 crosses the clock change (Nov 1).
        assert la["shift"] == [_d(15), _d(-2), "", None, "soon"]

    def test_both_dates_move_by_the_same_days(self, la):
        assert (la["plus1"]["startDate"], la["plus1"]["endDate"]) == (_d(1), _d(5))
        assert (la["plus7"]["startDate"], la["plus7"]["endDate"]) == (_d(7), _d(11))
        assert (la["minus3"]["startDate"], la["minus3"]["endDate"]) == (_d(-3), _d(1))
        assert (la["across"]["startDate"], la["across"]["endDate"]) == (_d(13), _d(17))

    def test_workdays_are_recounted_under_the_phases_week(self, la):
        assert la["plus1"]["workdays"] == 4      # Tue..Sat: Saturday is off
        assert la["plus7"]["workdays"] == 5      # the next Mon..Fri
        assert la["minus3"]["workdays"] == 3     # Fri..Tue: Fri, Mon, Tue
        assert la["sat"]["workdays"] == 5        # Tue..Sun with Saturdays worked: Sunday off

    def test_only_a_phase_with_a_stored_count_gets_one(self, la):
        assert la["noWd"] == {"startDate": _d(1), "endDate": _d(3)}
        assert la["noDates"] == {"startDate": "", "endDate": ""}
        assert la["startOnly"] == {"startDate": _d(2), "endDate": ""}

    def test_the_phase_given_is_not_changed(self, la):
        assert json.loads(la["unchanged"]) == {"startDate": _d(0), "endDate": _d(4), "workdays": 5}

    def test_same_answers_in_another_time_zone(self, node, source, la):
        assert _run(node, source, "Asia/Tokyo") == la


class TestFindingTheLink:
    def test_a_phases_task_is_found_in_any_list(self, la):
        assert la["taskFor"] == ["tB", "g2", None, None, None]

    def test_a_tasks_phase_is_the_one_pointing_at_it(self, la):
        # tB2 carries phaseId p2 (a Board duplicate) but p2 points at tB.
        assert la["phaseFor"] == ["j2", "p2", None, None, None]


def _fn(page, name):
    m = re.search(r"\nfunction " + re.escape(name) + r"\(.*?\n}\n", page, re.S)
    assert m, name
    return m.group(0)


def _schedule_tab(page):
    a = page.index("function wsRenderSchedule(container, job) {")
    b = page.index("function _mkProjectDoc(templateKey) {")
    return page[a:b]


class TestCalendarDrag:
    def test_one_move_checks_the_phase_before_changing_anything(self, page):
        body = _fn(page, "calMoveTask")
        assert "schPhaseForTask(" in body
        deny = body.index("_canAccess('jobs', 'edit')")
        assert deny < body.index("tk.start "), "the permission check must come before the task moves"
        assert "schMovedPhaseDates(" in body and "saveJobs()" in body

    def test_month_and_hour_grid_drops_share_it(self, page):
        assert page.count("calMoveTask(tid, diff") == 2
        assert "calMoveTask(tid, diff, slotH)" in page
        assert "function shiftDate(" not in page, "the Week grid's private copy of the move is back"
        assert page.count("bsDaysBetween(_calDragTask.sourceDate, cellDs)") == 1
        assert page.count("bsDaysBetween(_calDragHourTask.sourceDate, slotDs)") == 1


class TestScheduleTab:
    def test_edit_delete_and_calendar_check_jobs_edit_first(self, page):
        tab = _schedule_tab(page)
        assert "function _schCanEdit()" in tab
        assert "if (!_schCanEdit()) return; _showPhaseModal(p)" in tab
        assert "if (!_schCanEdit()) return; _showPhaseToCalendarModal(p)" in tab
        delete = tab[tab.index("db.onclick = function(ev){"):tab.index("acts.appendChild(eb)")]
        assert delete.index("_schCanEdit()") < delete.index("_confirmDestroyModal(")

    def test_deleting_a_phase_removes_only_its_own_task_when_allowed(self, page):
        tab = _schedule_tab(page)
        delete = tab[tab.index("db.onclick = function(ev){"):tab.index("acts.appendChild(eb)")]
        assert "schTaskForPhase(p," in delete
        assert "_pbCanDeleteTask(hit.task)" in delete
        assert "also.checked = true" in delete
        assert "if (now && _pbCanDeleteTask(now.task)) deleteTask(now.task.id, now.group.id)" in delete
        assert "sch_del_task_stays" in delete
        assert ".phaseId" not in delete

    def test_the_confirm_dialog_takes_an_extra_node(self, page):
        body = _fn(page, "_confirmDestroyModal")
        assert "opts.extra" in body

    def test_status_labels_are_resolved_when_drawn(self, page):
        cfg = page[page.index("var _phCfg = {"):page.index("var _phIcons")]
        assert "lbl:" not in cfg
        assert not re.search(r"cfg\.lbl", page)
        assert "ctlStatusLabel(phase.status)" in _schedule_tab(page)
        assert "ctlStatusLabel(ph.status)" in page

    def test_no_english_left_in_the_tab(self, page):
        allowed = {"'ArrowDown'", "'ArrowUp'", "'Enter'", "'Escape'"}
        found = set(re.findall(r"'[A-Z][a-zA-Z ,.%&?!—…\-]{2,80}'", _schedule_tab(page))) - allowed
        assert not found, sorted(found)
        assert "toLocaleDateString('en-US'" not in _schedule_tab(page)


def _keys(page, lang):
    start = page.index("\n  " + lang + ": {", page.index("var TRANSLATIONS"))
    body = page[start:start + 600000]
    return dict(re.findall(r"\b(sch_[a-z0-9_]+):'((?:[^'\\]|\\.)*)'", body.split("\n  }", 1)[0]))


class TestTranslations:
    def test_every_key_in_both_languages_with_the_same_placeholders(self, page):
        en, es = _keys(page, "en"), _keys(page, "es")
        assert len(en) > 100
        assert set(en) == set(es), sorted(set(en) ^ set(es))
        for k in en:
            assert set(re.findall(r"\{\w+\}", en[k])) == set(re.findall(r"\{\w+\}", es[k])), k

    def test_each_key_is_defined_once(self, page):
        # A key block inserted twice (a re-applied edit) would silently keep the older text.
        for k in ("sch_need_edit", "sch_moved_phase", "sch_qm_final_payment"):
            assert page.count(k + ":'") == 2, k

    def test_every_key_the_page_uses_exists(self, page):
        en = _keys(page, "en")
        used = set(re.findall(r"t\('(sch_[a-z0-9_]+)'\)", page)) | {"sch_qm_" + k for k in re.findall(
            r"'([a-z_]+)'", page[page.index("var QUICK_MS = ["):page.index("].map(function(k) { return t('sch_qm_' + k); });")])}
        assert used - set(en) == set()
