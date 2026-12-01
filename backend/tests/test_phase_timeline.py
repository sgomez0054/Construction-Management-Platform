"""


Page checks pin the fixes the feature depends on: the two "open a tab" helpers
start from the tabs a job actually shows (a template job used to be saved with
the Schedule tab alone), the Gantt no longer parses dates with new Date(), the
Timeline opens the workspace, inspection markers follow who may see them, and
every new string exists in English and Spanish.
"""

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
# CTL_DASHBOARD points the checks at another copy (fault injection, repo rule).
DASHBOARD = Path(os.environ.get("CTL_DASHBOARD") or (ROOT / "dashboard.html"))

FUNCTIONS = [
    "bsYmdMs", "bsMsYmd", "bsAddDays", "bsWeekday", "bsDaysBetween", "bsHolidays", "bsIsWorkday",
    "bsNextWorkday", "bsWorkdays",
    "ctlIsYmd", "ctlCountWorkdays", "ctlWorkOpts", "ctlWaitEnd", "ctlColor", "ctlTradeOf", "ctlLanes",
    "ctlJobRows", "ctlMatchTrade", "ctlTradeList", "ctlOverlaps", "ctlNowNext", "ctlWindow",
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
        pytest.fail("node is required on CI: these are the only tests of the Timeline's dates")
    pytest.skip("node not installed")


NODE_CHECKS = r"""
var R = {};
// Window: the month before through the month after.
R.win = [ctlWindow('2026-11-16'), ctlWindow('2027-01-10'), ctlWindow('2026-12-05')];
// Day grid across the clock change (Nov 1, 2026 in the US): Mondays and Saturdays by date string.
var w = ctlWindow('2026-11-16'), mondays = [], sats = [];
for (var d = 0; d < w.days; d++) { var ds = bsAddDays(w.start, d); if (bsWeekday(ds) === 1) mondays.push(ds); if (bsWeekday(ds) === 6) sats.push(ds); }
R.mondays = mondays; R.sats = sats.slice(0, 6);
// Work week of a phase.
R.wk = [
  ctlWorkOpts({ plan: { week: { sat: true, hol: false } }, startDate: '2027-01-04', endDate: '2027-01-08', workdays: 5 }),
  ctlWorkOpts({ startDate: '2027-01-04', endDate: '2027-01-08', workdays: 5 }),
  ctlWorkOpts({ startDate: '2027-01-04', endDate: '2027-01-09', workdays: 6 }),
  ctlWorkOpts({ startDate: '2026-12-21', endDate: '2026-12-28', workdays: 5 }),
  ctlWorkOpts({ startDate: '2026-12-21', endDate: '2026-12-28', workdays: 6 }),
  ctlWorkOpts({ startDate: '2027-01-04', endDate: '2027-01-08' })
];
R.wait = [
  ctlWaitEnd({ endDate: '2027-01-08', waitDays: 3 }),
  ctlWaitEnd({ endDate: '2026-12-24', waitDays: 1 }),
  ctlWaitEnd({ endDate: '2027-01-08', waitDays: 0 }),
  ctlWaitEnd({ endDate: '2027-01-08', waitDays: 2, plan: { week: { sat: true, hol: true } } })
];
var bars = { 'not-started': '#CBD5E1', 'complete': '#16A34A', 'delayed': '#DC2626' };
var job = {
  schedule: { startDate: '2027-01-10', endDate: '2027-01-20' },
  phases: [
    { id: 'b', name: 'Framing', startDate: '2027-02-01', endDate: '2027-02-18', status: 'not-started', color: '#D97706', trade: 'Framing', workdays: 14, items: [{ done: true }, {}, {}] },
    { id: 'a', name: 'Foundation', startDate: '2027-01-11', endDate: '2027-01-25', status: 'complete', color: 'red;background:url(x)', waitDays: 3, workdays: 11 },
    { id: 'c', name: 'No date', startDate: '', endDate: '' },
    { id: 'd', name: 'Backwards', startDate: '2027-02-05', endDate: '2027-02-01', status: 'delayed', color: '' }
  ],
  inspections: [{ scheduledDate: '2027-01-25', type: 'foundation', status: 'scheduled' }, { scheduledDate: '2027-02-18', status: 'cancelled' }],
  milestones: [{ kind: 'order', date: '2026-12-17', name: 'Order: windows', status: 'pending' }, { kind: 'order', date: '2027-01-02', status: 'complete' }, { date: '2027-01-05', name: 'Permit' }]
};
var jr = ctlJobRows(job, { statusBar: bars, inspections: true });
R.jr = { ids: jr.segs.map(function(s) { return s.id; }), undated: jr.undated, span: jr.span, lanes: jr.lanes,
  colors: jr.segs.map(function(s) { return s.color; }), back: jr.segs.filter(function(s) { return s.id === 'd'; }).map(function(s) { return [s.start, s.end]; })[0],
  wait: jr.segs[0].waitEnd, done: jr.segs.filter(function(s) { return s.id === 'b'; })[0].done,
  insp: jr.inspections, orders: jr.orders };
R.noInsp = ctlJobRows(job, { statusBar: bars, inspections: false }).inspections.length;
R.plain = ctlJobRows({ schedule: { startDate: '2027-01-10' } }).span;
R.plainEnd = ctlJobRows({ schedule: { startDate: '2027-01-10', endDate: '2027-01-12' } }).span;
R.nothing = ctlJobRows({}).span;
R.phasesOnly = ctlJobRows({ phases: [{ id: 'x', startDate: '2027-03-01', endDate: '2027-03-05' }] }).span;
// Lanes: three phases at once need three lanes; waiting keeps a lane busy.
var segs3 = [{ start: '2027-01-04', end: '2027-01-10' }, { start: '2027-01-05', end: '2027-01-06' }, { start: '2027-01-06', end: '2027-01-08' }, { start: '2027-01-11', end: '2027-01-12' }];
R.lanes3 = [ctlLanes(segs3), segs3.map(function(s) { return s.lane; })];
var segsW = [{ start: '2027-01-04', end: '2027-01-05', waitEnd: '2027-01-08' }, { start: '2027-01-07', end: '2027-01-07' }];
R.lanesW = [ctlLanes(segsW), segsW.map(function(s) { return s.lane; })];
R.trade = [ctlTradeOf({ trade: ' Concrete ' }), ctlTradeOf({ category: 'Roofing' }),
  ctlTradeOf({ assigneeRef: { type: 'sub', id: 's1' } }, { s1: { trade: 'Plumbing' } }), ctlTradeOf({ assigneeRef: { type: 'crew', id: 's1' } }, { s1: { trade: 'Plumbing' } })];
var rows = [
  { id: 'j1', title: 'Miller Addition', segs: [{ name: 'Framing', trade: 'Framing', start: '2027-02-01', end: '2027-02-18' }, { name: 'Pour', trade: 'Concrete', start: '2027-01-11', end: '2027-01-12' }] },
  { id: 'j2', title: 'Patel Deck', segs: [{ name: 'Deck framing', trade: '', start: '2027-02-12', end: '2027-02-23' }] },
  { id: 'j3', title: 'Chen driveway', segs: [{ name: 'Pour', trade: 'concrete', start: '2027-01-20', end: '2027-01-21' }] }
];
var win = { start: '2027-01-01', end: '2027-03-31' };
R.tradeList = ctlTradeList(rows);
R.ov = ctlOverlaps(rows, 'Framing', win);
R.ovNone = ctlOverlaps(rows, 'Concrete', win);
R.ovNull = ctlOverlaps(rows, '', win);
R.match = [ctlMatchTrade({ name: 'Deck framing', trade: '' }, 'framing'), ctlMatchTrade({ name: 'Pour', trade: 'Concrete' }, 'Framing'), ctlMatchTrade({ name: 'x' }, '')];
var nsegs = ctlJobRows({ phases: [
  { id: 'b', name: 'Framing', startDate: '2027-02-01', endDate: '2027-02-18', workdays: 14 },
  { id: 'a', name: 'Foundation', startDate: '2027-01-11', endDate: '2027-01-25', waitDays: 3, workdays: 11 } ] }).segs;
function nn(today) { var x = ctlNowNext(nsegs, today); return { now: x.now ? [x.now.seg.id, x.now.waiting, x.now.day || 0, x.now.of || 0] : null, next: x.next ? x.next.id : null }; }
R.nn = { before: nn('2027-01-05'), first: nn('2027-01-11'), mid: nn('2027-01-19'), wait: nn('2027-01-27'), between: nn('2027-01-30'), last: nn('2027-02-18'), after: nn('2027-03-01') };
console.log(JSON.stringify(R));
"""


def _run(node, source, tz):
    out = subprocess.run([node, "-e", source + "\n" + NODE_CHECKS], capture_output=True, text=True,
                         env=dict(os.environ, TZ=tz), timeout=60)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


@pytest.fixture(scope="module")
def la(node, source):
    return _run(node, source, "America/Los_Angeles")


class TestWindowAndGrid:
    def test_window_is_the_month_before_to_the_month_after(self, la):
        assert la["win"] == [
            {"start": "2026-10-01", "end": "2026-12-31", "days": 92},
            {"start": "2026-12-01", "end": "2027-02-28", "days": 90},
            {"start": "2026-11-01", "end": "2027-01-31", "days": 92},
        ]

    def test_day_grid_is_right_across_the_clock_change(self, la):
        # Mondays of Oct-Dec 2026, by date: the old grid labelled every day
        # after Nov 1 one day early in US time zones.
        assert la["mondays"][:7] == ["2026-10-05", "2026-10-12", "2026-10-19", "2026-10-26",
                                     "2026-11-02", "2026-11-09", "2026-11-16"]
        assert la["sats"][4:] == ["2026-10-31", "2026-11-07"]

    def test_same_answers_in_another_time_zone(self, node, source, la):
        tokyo = _run(node, source, "Asia/Tokyo")
        for k in ("win", "mondays", "wk", "wait", "jr", "lanes3", "ov", "nn"):
            assert tokyo[k] == la[k], k


class TestPhases:
    def test_work_week_is_stored_or_inferred(self, la):
        assert la["wk"] == [
            {"sat": True, "holidays": False},
            {"sat": False, "holidays": True},    # Mon-Fri fits
            {"sat": True, "holidays": True},     # 6 workdays Mon..Sat
            {"sat": False, "holidays": True},    # Christmas skipped: 5 workdays
            {"sat": False, "holidays": False},   # Christmas worked: 6 workdays
            {"sat": False, "holidays": True},    # nothing to infer from: the default
        ]

    def test_waiting_ends_after_its_workdays(self, la):
        assert la["wait"] == ["2027-01-13", "2026-12-28", "", "2027-01-11"]

    def test_job_rows(self, la):
        jr = la["jr"]
        assert jr["ids"] == ["a", "b", "d"]                    # sorted by start; undated left out
        assert jr["undated"] == 1
        assert jr["back"] == ["2027-02-05", "2027-02-05"]      # end before start: one day
        assert jr["colors"] == ["#16A34A", "#D97706", "#DC2626"]  # a bad colour falls back to the status colour
        assert jr["wait"] == "2027-01-28"
        assert jr["done"] == 1
        assert jr["insp"] == [{"date": "2027-01-25", "type": "foundation", "status": "scheduled"}]
        assert jr["orders"] == [{"date": "2026-12-17", "name": "Order: windows"}]
        assert jr["span"] == {"start": "2027-01-10", "end": "2027-02-18"}

    def test_spans_without_phases_keep_the_old_rule(self, la):
        assert la["plain"] == {"start": "2027-01-10", "end": "2027-02-09"}
        assert la["plainEnd"] == {"start": "2027-01-10", "end": "2027-01-12"}
        assert la["nothing"] is None
        assert la["phasesOnly"] == {"start": "2027-03-01", "end": "2027-03-05"}

    def test_inspections_only_for_who_may_see_them(self, la):
        assert la["noInsp"] == 0

    def test_lanes(self, la):
        assert la["lanes3"] == [3, [0, 1, 2, 0]]                # the 4th starts after lane 0 is free
        assert la["lanesW"] == [2, [0, 1]]                      # waiting keeps lane 0 busy

    def test_trade_of(self, la):
        assert la["trade"] == ["Concrete", "Roofing", "Plumbing", ""]


class TestTradeHighlight:
    def test_trade_list_counts_case_insensitively(self, la):
        assert la["tradeList"] == ["Concrete", "Framing"]

    def test_double_booking_names_the_jobs_and_skips_weekends(self, la):
        # Miller framing Feb 1-18 and Patel "Deck framing" Feb 12-23: workdays
        # Feb 12, 15-18 (the 13th and 14th are a weekend) merge into one range.
        assert la["ov"] == {"ranges": [["2027-02-12", "2027-02-18"]], "jobs": ["Miller Addition", "Patel Deck"]}

    def test_no_overlap_and_no_trade(self, la):
        assert la["ovNone"] == {"ranges": [], "jobs": []}
        assert la["ovNull"] is None
        assert la["match"] == [True, False, True]


class TestNowNext:
    def test_where_a_job_is(self, la):
        nn = la["nn"]
        assert nn["before"] == {"now": None, "next": "a"}
        assert nn["first"] == {"now": ["a", False, 1, 11], "next": "b"}
        assert nn["mid"] == {"now": ["a", False, 7, 11], "next": "b"}
        assert nn["wait"] == {"now": ["a", True, 0, 0], "next": "b"}   # cure until Jan 28
        assert nn["between"] == {"now": None, "next": "b"}
        assert nn["last"] == {"now": ["b", False, 14, 14], "next": None}
        assert nn["after"] == {"now": None, "next": None}


def _fn(page, name):
    a = page.index("function " + name + "(")
    b = page.index("\n}\n", a)
    return page[a:b]


class TestPageSource:
    def test_tab_helpers_start_from_the_tabs_a_job_shows(self, page):
        for name in ("bsEnsureScheduleTab", "wsOpenOrEnableTab"):
            body = _fn(page, name)
            assert "jobWsGetModules(job).slice()" in body, name
            assert "job.moduleOrder.slice() : []" not in body, name

    def test_workspace_repair_keeps_a_template_jobs_tabs(self, page):
        # A job with no stored tabs used to be repaired to ['overview'] on its
        # first open, hiding every other tab.
        body = _fn(page, "_wsValidateJobWorkspace")
        assert "_jobWsGetModulesRaw(job).slice()" in body
        assert "job.enabledModules.slice() : ['overview']" not in body

    def test_gantt_reads_dates_as_strings(self, page):
        for name in ("calRenderGantt", "calRenderTimelineMobile", "ctlBuildRows"):
            body = _fn(page, name)
            assert "new Date(job.schedule" not in body and "86400000" not in body, name
            assert "goJobDetail" not in body, name

    def test_inspection_markers_follow_the_inspections_tab(self, page):
        assert "_wsCanView('inspections')" in _fn(page, "ctlBuildRows")

    def test_open_in_the_job_adds_the_tab_through_the_safe_helper(self, page):
        body = _fn(page, "ctlOpenSchedule")
        assert "bsEnsureScheduleTab(job)" in body and "goJobWorkspace(job.id, 'schedule')" in body


    def test_timeline_title(self, page):
        assert "calMode==='gantt'" in _fn(page, "calTitle")

    def test_every_new_key_is_translated(self, page):
        keys = set(re.findall(r"t\('(ctl_[a-z0-9_]+)'\)", page))
        keys |= set(re.findall(r"'(ctl_legend_[a-z]+)'", page))
        keys |= {"ctl_st_" + s for s in ("not_started", "in_progress", "complete", "delayed", "on_hold")}
        en = page[page.index("\n  en: {"):page.index("\n  es: {")]
        es = page[page.index("\n  es: {"):page.index("\n  en: {", page.index("\n  es: {"))]
        for k in sorted(keys):
            assert re.search(r"\b" + k + r":'", en), "missing en " + k
            assert re.search(r"\b" + k + r":'", es), "missing es " + k
