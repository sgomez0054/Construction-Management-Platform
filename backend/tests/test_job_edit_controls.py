"""

A control that changes a job carries data-job-edit="<spec>". el() hides it
(a field is disabled) when it is created for someone without the permission,
and one capture listener stops a click, change, typing or drag on it before
any handler runs. The server's rule for a job save is jobs.edit (/api/sync),
so that is the browser's rule too.
"""

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from page_helpers import DASHBOARD, _extract

DASH = DASHBOARD.read_text(encoding="utf-8")


def _fn_body(name):
    m = re.search(r"^function " + re.escape(name) + r"\(", DASH, re.M)
    assert m, name
    depth, i = 0, DASH.index("{", m.start())
    while True:
        c = DASH[i]
        depth += c == "{"
        depth -= c == "}"
        if depth == 0:
            return DASH[m.start():i + 1]
        i += 1


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_the_rule_reads_every_part_of_a_spec(tmp_path):
    lines = DASH.split("\n")
    src = "\n".join(_extract(lines, n, "function") for n in ("_jobEditAllowed",))
    src += r"""
var PERMS = { 'jobs:edit': false, 'jobs:delete': false, 'jobs:view': true, 'invoices:edit': true, 'materials:edit': true };
function _canAccess(d, a) { return !!PERMS[d + ':' + a]; }
var out = ['jobs', '', null, 'jobs:delete', 'invoices,jobs', 'invoices', 'materials', 'jobs:view', ' materials , invoices '].map(function(s){ return _jobEditAllowed(s); });
PERMS['jobs:edit'] = true;
out.push(_jobEditAllowed('jobs'), _jobEditAllowed('invoices,jobs'), _jobEditAllowed('jobs:delete'));
console.log(JSON.stringify(out));
"""
    (tmp_path / "r.js").write_text(src, encoding="utf-8")
    out = json.loads(subprocess.run(["node", str(tmp_path / "r.js")], capture_output=True, text=True, check=True).stdout)
    assert out == [False, False, False, False, False, True, True, True, True, True, True, False]


class TestTheTwoEnforcementPoints:
    def test_el_applies_the_rule_when_a_tagged_node_is_made(self):
        body = _fn_body("el")
        assert "attrs['data-job-edit'] !== undefined || attrs['data-job-guard'] !== undefined" in body
        assert "_jobEditApply(node)" in body

    def test_a_field_is_disabled_and_anything_else_is_hidden(self):
        body = _fn_body("_jobEditApply")
        assert "node.disabled = true" in body and "node.style.display = 'none'" in body

    def test_one_capture_listener_stops_actions_before_handlers(self):
        assert "['click', 'change', 'beforeinput', 'dragstart', 'drop', 'pointerdown', 'keydown']" in DASH
        assert "e.stopImmediatePropagation();" in _fn_body("_jobEditBlock")
        assert re.search(r"document\.addEventListener\(ev, function\(e\) \{[\s\S]{0,600}_jobEditBlock\(e\);\s*\}, true\);", DASH)


class TestEveryJobScreenIsTagged:

    def test_the_empty_state_button_is_tagged(self):
        assert "'data-job-edit': editSpec || 'jobs'" in _fn_body("_wsmodEmptyState")

    def test_the_header_detail_page_and_list(self):
        assert "var statusSel = el('select', { cls: 'pws-qa-btn', 'data-job-edit': 'jobs' });" in DASH
        assert "'data-job-edit': 'jobs:delete', 'data-job-own': job.id }, 'Delete');" in DASH
        detail = _fn_body("renderJobDetail")
        assert detail.count("data-job-edit") >= 25
        assert "var notesTa = el('textarea',{ 'data-job-edit':'jobs'," in detail
        assert "if (checkedJobIds.size > 0 && _bulkJobsDeletable())" in DASH

    def test_render_time_saves_wait_for_the_permission(self):
        assert "if (_jobEditAllowed('jobs')) saveJobs();" in _fn_body("ensureProjectWorkspace")
        assert "if (!_jobEditAllowed('jobs')) return;" in _fn_body("_migratePhotoToStorage")

    def test_customizing_needs_jobs_edit(self):
        assert "var canCustomize  = _wsCanCustomize() && _jobEditAllowed('jobs');" in DASH
        assert "if (!_wsCanCustomize() || !_jobEditAllowed('jobs')) {" in _fn_body("openCustomizeWorkspace")

    def test_both_languages_have_the_messages(self):
        for key in ("job_need_edit", "job_need_delete", "job_view_only_note"):
            assert len(re.findall(r"\b" + key + r":'", DASH)) == 2, key


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_a_person_may_delete_their_own_job(tmp_path):
    lines = DASH.split("\n")
    src = "\n".join(_extract(lines, n, "function") for n in
                    ("_jobEditAllowed", "_jobIsMine", "_jobCanDelete", "_jobEditNodeOk"))
    src += r"""
var PERMS = { 'jobs:delete': false };
function _canAccess(d, a) { return !!PERMS[d + ':' + a]; }
var ME = 'u1';
function _boardMyId() { return ME; }
var JOBS = [{ id: 'j1', _owner: 'u1' }, { id: 'j2', _owner: 'u2' }, { id: 'j3' }];
function node(own) { return { getAttribute: function(k) { return k === 'data-job-own' ? own : null; } }; }
var out = [
  _jobCanDelete(JOBS[0]), _jobCanDelete(JOBS[1]), _jobCanDelete(JOBS[2]), _jobCanDelete(null),
  _jobEditNodeOk(node('j1'), 'jobs:delete'), _jobEditNodeOk(node('j2'), 'jobs:delete'),
  _jobEditNodeOk(node('j3'), 'jobs:delete'), _jobEditNodeOk(node(null), 'jobs:delete'),
  _jobEditNodeOk(node('nope'), 'jobs:delete')
];
ME = '';
out.push(_jobCanDelete({ id: 'x', _owner: '' }));
PERMS['jobs:delete'] = true; ME = 'u1';
out.push(_jobCanDelete(JOBS[1]), _jobEditNodeOk(node('j2'), 'jobs:delete'));
console.log(JSON.stringify(out));
"""
    (tmp_path / "o.js").write_text(src, encoding="utf-8")
    out = json.loads(subprocess.run(["node", str(tmp_path / "o.js")], capture_output=True, text=True, check=True).stdout)
    assert out == [True, False, False, False, True, False, False, False, False, False, True, True]


class TestOwnJobs:
    def test_every_job_delete_is_tagged_with_its_job(self):
        assert DASH.count("'data-job-own': ") == 2
        assert "'data-job-edit':'jobs:delete', 'data-job-own': id, cls:'action-btn danger'" in DASH
        assert DASH.count("bgDelete('jobs'") == 3

    def test_a_delete_keeps_the_device_list_without_the_edit_gate(self):
        assert "if (_canAccess('jobs', 'edit')) { saveJobs(); return; }" in _fn_body("_jobsAfterDelete")
        assert DASH.count("_jobsAfterDelete();") == 3

    def test_a_new_job_is_the_persons_own(self):
        assert "_owner: (typeof _boardMyId === 'function' && _boardMyId()) || undefined," in _fn_body("mkJob")

    def test_the_server_says_whose_job_it_is_on_every_read(self):
        import main
        assert main._job_with_owner({"user_id": "u9", "data": {"id": "j", "_owner": "forged"}}) == {"id": "j", "_owner": "u9"}
        assert main._job_with_owner({"user_id": None, "data": {"id": "j", "_owner": "forged"}}) == {"id": "j"}
        src = Path(main.__file__).read_text(encoding="utf-8")
        assert "return [_job_with_owner(r) for r in rows]" in src
        assert "return _job_with_owner(_get_one_org_aware(\"jobs\", job_id" in src


class TestRoundTwo:
    def test_making_a_job_needs_jobs_edit_before_anything_changes(self):
        for fn in ("convertQuoteToJob", "openNewProjectWizard", "duplicateJob", ):
            body = _fn_body(fn)
            i = body.index("_jobEditAllowed('jobs")
            assert "mkJob()" not in body[:i] and "JOBS.push" not in body[:i], fn
        assert "{cls:'btn-new-job', 'data-job-edit':'jobs'}" in DASH
        assert "Studio.attachRowActions && _jobEditAllowed('jobs')" in DASH

    def test_header_edit_and_invoice_are_tagged(self):
        assert "{ cls: 'pws-qa-btn', 'data-job-edit': 'jobs' }, t('wsh_edit_project'));" in DASH
        # Create invoice is tagged only when it would create (a plan-less job
        # that already has an invoice only opens it, for anyone).
        assert "if (!_hdrOpensInvoice) { invBtn.setAttribute('data-job-edit', 'invoices,jobs'); _jobEditApply(invBtn); }" in DASH

    def test_a_document_closes_and_prints_without_saving_for_a_viewer(self):
        detail = _fn_body("_dmodOpenDetail")
        assert "if (!_canSaveDoc()) { overlay.remove(); return; }" in detail
        assert "if (!_canSaveDoc()) _jobEditReadOnly(box);" in detail
        full = _fn_body("_dmodOpenFullEditor")
        assert "if (!_jobEditAllowed('jobs')) return;" in full
        assert "if (!_jobEditAllowed('jobs')) _jobEditReadOnly(box);" in full

    def test_the_phase_row_is_not_guarded_only_its_reorder(self):
        sched = _fn_body("wsRenderSchedule")
        assert "item.setAttribute('data-job-guard'" not in sched
        assert "item.draggable = _jobEditAllowed('jobs');" in sched
        assert "if (!_jobEditAllowed('jobs')) { _phDragId = null; return; }" in sched
        assert "'pws-ph-grip', title:t('sch_drag_reorder'), 'data-job-edit':'jobs' }" in sched

    def test_visit_crew_is_shown_and_its_menu_hidden(self):
        assert "var crewBtn = el('button',{ 'data-job-guard':'jobs',cls:'jv-crew-btn'" in DASH
        assert "el('button',{ 'data-job-edit':'jobs',cls:'jv-more-btn'" in DASH

    def test_adding_a_tab_needs_jobs_edit(self):
        assert "_wsCanCustomize() && _jobEditAllowed('jobs')" in _fn_body("wsOpenOrEnableTab")
        assert "_wsCanCustomize() && _jobEditAllowed('jobs')" in _fn_body("bsEnsureScheduleTab")

    def test_estimates_tab_needs_estimates_edit(self):
        assert "'+ New Estimate', _openNewEstimate, null, 'estimates'));" in DASH
        assert "{ 'data-job-edit':'estimates', cls:'pws-qa-btn primary'" in DASH
        assert "'data-job-edit': editSpec || 'jobs'" in _fn_body("_wsmodEmptyState")


class TestReviewRoundTwo:


    def test_a_teammates_copy_never_sets_whose_job_it_is(self):
        assert "if (local && local._owner) j._owner = local._owner;" in DASH

    def test_the_full_editor_escape_unhooks_once_closed(self):
        assert "if (!overlay.isConnected) { document.removeEventListener('keydown', escHandler); return; }" in _fn_body("_dmodOpenFullEditor")

