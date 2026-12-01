"""

The pure helpers run in node against the real dashboard.html; the two send
paths are pinned by their text. CI runs plain `pytest -q` from backend/, so
this file puts backend/ on the path itself.
"""
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_auth_refresh_rules import _fn  # noqa: E402
from page_helpers import DASHBOARD as _REPO_DASHBOARD  # noqa: E402

DASHBOARD = Path(os.environ.get("CMP_DASHBOARD") or _REPO_DASHBOARD)


@pytest.fixture(scope="module")
def lines():
    return DASHBOARD.read_text(encoding="utf-8").split("\n")


@pytest.fixture(scope="module")
def dash(lines):
    return "\n".join(lines)


def _node():
    node = shutil.which("node")
    if not node:
        if os.environ.get("CI"):
            pytest.fail("node is required on CI")
        pytest.skip("node not installed")
    return node


def _run(script):
    p = subprocess.run([_node(), "-"], input=script, capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr[-2000:]
    return json.loads(p.stdout.strip().splitlines()[-1])


class TestRefusals:
    def test_each_answer_is_read_right(self, lines):
        cases = [({"__forbidden": True}, "email_refused_perm"),
                 ({"__failed": True, "status": 404}, "email_refused_gone"),
                 ({"__failed": True, "status": 409}, "email_refused_cancelled"),
                 ({"__failed": True, "status": 422}, "email_refused_no_email"),
                 ({"__failed": True, "status": 502}, ""), ({"__failed": True, "status": 503}, ""),
                 (None, ""), ({"__rateLimit": True}, ""), ({"sent": True, "to": "x"}, "")]
        got = _run(_fn(lines, "_emailRefusalKey") + "\nconsole.log(JSON.stringify(" + json.dumps([c for c, _ in cases]) +
                   ".map(_emailRefusalKey)));")
        assert got == [k for _, k in cases]

    def test_every_refusal_is_worded_in_both_languages(self, dash):
        for key in ("email_refused_perm", "email_refused_gone", "email_refused_cancelled", "email_refused_no_email"):
            assert len(re.findall(r"\b" + key + r":", dash)) == 2, key


class TestWaitForTheSave:
    SCRIPT = """
var _bgSyncPending = {}, _pendingSync = {}, _dirtyIds = { invoices: new Set(['I-1']) }, _refusedIds = { invoices: new Set() }, _failedSyncSticky = {};
var flushed = 0; function bgSyncFlush() { flushed++; }
var t0 = Date.now(), out = {};
(async function() {
  // a save in flight for 700 ms, then the id is clean
  _bgSyncPending.invoices = true;
  setTimeout(function() { _bgSyncPending.invoices = false; _dirtyIds.invoices.delete('I-1'); }, 700);
  out.settled = await _recSettled('invoices', 'I-1', 5000);
  out.waited = Date.now() - t0;
  // nothing pending at all: still not on the first look
  var t1 = Date.now(); out.clean = await _recSettled('invoices', 'I-1', 5000); out.cleanWaited = Date.now() - t1;
  // never settles: gives up after the wait, false
  _dirtyIds.invoices.add('I-2'); _bgSyncPending.invoices = true;
  var t2 = Date.now(); out.stuck = await _recSettled('invoices', 'I-2', 900); out.stuckWaited = Date.now() - t2;
  // a refused save ends the wait (the server keeps what it had), false
  _bgSyncPending.invoices = false; _refusedIds.invoices.add('I-2');
  out.refused = await _recSettled('invoices', 'I-2', 5000);
  out.flushed = flushed;
  console.log(JSON.stringify(out));
})();
"""

    def test_it_waits_for_this_records_save(self, lines):
        got = _run(_fn(lines, "_recSettled") + self.SCRIPT)
        # a 700 ms timer can fire a millisecond early on a busy runner (CI, 2026-11-21: 699)
        assert got["settled"] is True and got["waited"] >= 690
        assert got["clean"] is True and got["cleanWaited"] >= 350
        assert got["stuck"] is False and 850 <= got["stuckWaited"] < 2500
        assert got["refused"] is False
        assert got["flushed"] == 4


class TestTheSendPaths:
    """
    "sent" (B-D1). How each answer is handled is played in node in
    test_send_functions.py; these pin the shape."""


    def test_quote_email_waits_sends_only_the_id_and_reads_the_answer(self, lines):
        f = _fn(lines, "_qtSendEmail")
        assert f.index("var was = qtMarkSent(q);") < f.index("_recSettled('quotes', q.id, 15000)")
        assert f.index("_recSettled('quotes', q.id, 15000)") < f.index("apiCall('POST', '/api/email/quote'")
        assert "var body = { quote: { id: q.id } };" in f and "apiCall('POST', '/api/email/quote', body, { wantErrorDetail: true })" in f
        assert "if (card && opts.expectTo) body.quote.expect_to = opts.expectTo;" in f
        assert "if (why) { _qtTakeBack(q.id, was); if (!card) showToast(t(why)); return done({ refused: why }); }" in f
        assert "{quote:quote}" not in f and "if (!saved) return { __unsaved: true };" in f
        # one send per quote at a time (renderQuotes replaces the button mid-wait)
        assert "if (_qtSendInFlight[q.id]) return Promise.resolve({ busy: true });" in _fn(lines, "qtSend")
        assert "_qtSendInFlight[q.id] = true;" in f and "delete _qtSendInFlight[q.id];" in f
        # success is said only after the answer was read
        assert f.index("var why = _emailRefusalKey(r);") < f.index("t('ok_quote_emailed')")

    def test_every_quote_send_goes_through_qtSend(self, dash):
        i = dash.index("sendEmailBtn.onclick=function(){")
        assert "qtSend(quote, 'email')" in dash[i:dash.index("btnGrp.appendChild(sendEmailBtn);", i)]
        assert "sendTextBtn.onclick=function(){ qtSend(quote, 'text'); };" in dash
        # the only writer of a quote's sent mark (q, in qtMarkSent and its take-back),
        # besides Duplicate, which clears it on the copy
        assert sorted(re.findall(r"(\w+)\.sentAt\s*=(?!=)", dash)) == ["copy", "q", "q"]
        assert len(re.findall(r"status\s*=\s*'awaiting-response'", dash)) == 1

    def test_no_page_code_posts_a_whole_document_to_an_email_route(self, dash):
        calls = list(re.finditer(r"apiCall\(\s*'POST'\s*,\s*'/api/email/(invoice|quote)'\s*,\s*([^,)]*)", dash))
        assert len(calls) == 2
        for m in calls:
            # the body is the id alone (plus, from the card, the address it showed)
            assert m.group(2).strip() == "body", m.group(0)
        bodies = re.findall(r"var body = \{ (invoice|quote): \{ id: (inv|q)\.id \} \};", dash)
        assert sorted(b[0] for b in bodies) == ["invoice", "quote"]
