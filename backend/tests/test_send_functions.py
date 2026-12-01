"""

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
os.environ.setdefault("SUPABASE_URL", "https://dummy.supabase.co")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "dummy-test-key")

from test_auth_refresh_rules import _fn  # noqa: E402
from page_helpers import DASHBOARD as _REPO_DASHBOARD  # noqa: E402

DASHBOARD = Path(os.environ.get("CMP_DASHBOARD") or _REPO_DASHBOARD)

FUNCTIONS = ["invMarkSent", "invSendEmail", "invSendText", "_emailRefusalKey", "_emailNotSent", "qtMarkSent", "_qtTakeBack",
             "_qtWent", "_qtTextReady", "_qtLinkReady", "qtSend", "_qtSendEmail", "_qtSendText",
             "_doSendQuoteText", "quoteSubtotal", "fmtTaxPct", 
             ]
VARS = ["INV_PAY_METHODS"]

STUBS = r"""
var INVOICES = [], QUOTES = [], SETTINGS = { companyName: 'Co' }, ev = [], navs = [], prints = 0, mailApp = 0, miles = 0;
var canEdit = true, ready = true, settled = true, answer = { sent: true, to: 'stored@x.com' }, onPost = null;
var _qtSendInFlight = {}, _invEmailInFlight = {}, _dirtyIds = {}, _bgSyncPending = {}, _pendingSync = {};
function showToast(m) { ev.push('toast:' + m); }
function t(k) { return k; }
function mt(l, k) { return k; }
function _canAccess() { return canEdit; }
function _invRepaintSent() {}
function saveInvoices() { ev.push('saveInv:' + INVOICES.map(function(i) { return i.status; }).join(',')); }
function saveQuotes() { ev.push('saveQt:' + QUOTES.map(function(q) { return q.status; }).join(',')); }
function _invRepaintDetail() {} function invPollRerender() {} function _qtRepaintDetail() {}
function invReadyToSend(inv) { if (ready && !inv.public_token) inv.public_token = 'tok'; return Promise.resolve(ready); }
function _recSettled() { return Promise.resolve(settled); }
function quoteNumberSettled() { return Promise.resolve(); }
function _numApplyServer() {}
function apiCall(m, path, body) {
  ev.push('post:' + path + ':' + JSON.stringify(body));
  if (m === 'GET') return Promise.resolve({ public_token: 'qtok' });
  if (onPost) onPost();
  return Promise.resolve(answer);
}
function clientMsgLang() { return 'en'; }
function invMessageLines() { return ['hello']; }
function printInvoice() { prints++; }
function sendQuoteEmail() { mailApp++; }
function crwLocalDate() { return '2026-11-20'; }
function fmtMoney(n) { return '$' + Number(n).toFixed(2); }
function _maybeMilestone() { miles++; }
function _promptModal() { ev.push('prompt'); }
function asstRef() { return 'ref'; }
Object.defineProperty(globalThis, 'navigator', { configurable: true, writable: true,
  value: { clipboard: { writeText: function() { ev.push('copied'); return Promise.resolve(); } } } });   // node has its own
var window = { location: {} };
Object.defineProperty(window.location, 'href', { set: function(v) { navs.push(v); } });
window.location.origin = 'https://app.example';
function reset() {
  INVOICES.length = 0; QUOTES.length = 0; ev = []; navs = []; prints = 0; mailApp = 0; miles = 0;
  canEdit = true; ready = true; settled = true; answer = { sent: true, to: 'stored@x.com' }; onPost = null;
  _qtSendInFlight = {}; _invEmailInFlight = {}; _dirtyIds = {}; _bgSyncPending = {}; _pendingSync = {};
}
function inv(o) { var i = Object.assign({ id: 'I1', status: 'draft', client: { email: 'd@x.com', phone: '(512) 555-0142' } }, o || {}); INVOICES.push(i); return i; }
function qt(o) { var q = Object.assign({ id: 'Q1', status: 'draft', quoteNum: 7, lineItems: [], client: { email: 'd@x.com', phone: '(512) 555-0142' } }, o || {}); QUOTES.push(q); return q; }
var wait = function(ms) { return new Promise(function(r) { setTimeout(r, ms); }); };
"""


@pytest.fixture(scope="module")
def page():
    return DASHBOARD.read_text(encoding="utf-8")


def _node():
    node = shutil.which("node")
    if not node:
        if os.environ.get("CI"):
            pytest.fail("node is required on CI")
        pytest.skip("node not installed")
    return node


def _src(page):
    lines = page.split("\n")
    out = [STUBS]
    for name in VARS:
        m = re.search(r"^var " + name + r" = .*?;", page, re.M)
        assert m, name
        out.append(m.group(0))
    out += [_fn(lines, name) for name in FUNCTIONS]
    return "\n".join(out)


def _run(page, body):
    script = _src(page) + "\n(async function() { var R = {};\n" + body + "\nconsole.log(JSON.stringify(R)); })();"
    p = subprocess.run([_node(), "-"], input=script, capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr[-3000:]
    return json.loads(p.stdout.strip().splitlines()[-1])


class TestInvoiceEmail:
    def test_marked_sent_only_after_the_servers_yes(self, page):
        r = _run(page, """
          var i = inv();
          R.out = await invSendEmail(i);
          R.status = i.status; R.dateSent = i.dateSent; R.ev = ev;""")
        assert r["out"] == {"ok": True, "to": "stored@x.com"}
        assert r["status"] == "sent" and r["dateSent"] == "2026-11-20"
        post = next(n for n, e in enumerate(r["ev"]) if e.startswith("post:/api/email/invoice"))
        save = next(n for n, e in enumerate(r["ev"]) if e == "saveInv:sent")
        assert post < save
        assert "toast:✓ ok_invoice_emailed stored@x.com" in r["ev"]      # the address the server used

    @pytest.mark.parametrize("answer, key", [
        ({"__forbidden": True}, "email_refused_perm"), ({"__failed": True, "status": 404}, "email_refused_gone"),
        ({"__failed": True, "status": 409}, "email_refused_cancelled"), ({"__failed": True, "status": 422}, "email_refused_no_email")])
    def test_a_refusal_leaves_it_as_it_was(self, page, answer, key):
        r = _run(page, "answer = " + json.dumps(answer) + """;
          var i = inv(); R.out = await invSendEmail(i); await wait(900);
          R.status = i.status; R.dateSent = i.dateSent || null; R.saves = ev.filter(function(e){ return e.indexOf('saveInv') === 0; }).length;
          R.navs = navs.length; R.prints = prints;""")
        assert r["out"] == {"refused": key}
        assert r["status"] == "draft" and r["dateSent"] is None and r["saves"] == 0
        assert r["navs"] == 0 and r["prints"] == 0

    @pytest.mark.parametrize("setup, out", [
        # the server said nothing went: worth another try
        ("answer = { __failed: true, status: 502 };", {"failed": "down"}), ("answer = { __failed: true, status: 503 };", {"failed": "down"}),
        ("answer = { __rateLimit: true };", {"failed": "down"}), ("answer = { __planRequired: true };", {"failed": "down"}),
        ("settled = false;", {"failed": "unsaved"}), ("ready = false;", {"failed": "unsaved"}),
        # after the request went out, no answer or a server error says nothing about the email: it may have gone (review F1)
        ("answer = null;", {"unknown": True}), ("answer = { __failed: true, status: 500 };", {"unknown": True}),
        ("answer = { __failed: true, status: 504 };", {"unknown": True})])
    def test_from_the_card_a_failure_opens_nothing_and_marks_nothing(self, page, setup, out):
        r = _run(page, setup + """
          var i = inv(); R.out = await invSendEmail(i, { card: true }); await wait(900);
          R.status = i.status; R.navs = navs.length; R.prints = prints; R.toasts = ev.filter(function(e){ return e.indexOf('toast') === 0; });""")
        assert r["out"] == out
        assert r["status"] == "draft" and r["navs"] == 0 and r["prints"] == 0 and r["toasts"] == []

    def test_only_the_card_names_the_address_it_showed(self, page):
        r = _run(page, """var i = inv();
          await invSendEmail(i, { card: true, expectTo: 'd@x.com' }); await invSendEmail(i, { expectTo: 'd@x.com' });
          R.posts = ev.filter(function(e){ return e.indexOf('post:') === 0; });""")
        assert r["posts"] == ['post:/api/email/invoice:{"invoice":{"id":"I1","expect_to":"d@x.com"}}',
                              'post:/api/email/invoice:{"invoice":{"id":"I1"}}']


    def test_your_own_button_still_opens_the_mail_app_and_that_counts_as_sent(self, page):
        r = _run(page, """answer = null;
          var i = inv(); R.out = await invSendEmail(i); await wait(900);
          R.status = i.status; R.navs = navs; R.prints = prints;""")
        assert r["out"] == {"fallback": True} and r["status"] == "sent"
        assert r["prints"] == 1 and len(r["navs"]) == 1 and r["navs"][0].startswith("mailto:d%40x.com")

    def test_a_paid_invoice_stays_paid_and_keeps_its_first_send_date(self, page):
        r = _run(page, """var i = inv({ status: 'paid', dateSent: '2026-10-01' });
          R.out = await invSendEmail(i); R.status = i.status; R.dateSent = i.dateSent;""")
        assert r["out"]["ok"] and r["status"] == "paid" and r["dateSent"] == "2026-10-01"

    def test_one_at_a_time_and_only_with_edit_permission(self, page):
        r = _run(page, """var i = inv();
          var a = invSendEmail(i), b = await invSendEmail(i); R.second = b; await a;
          canEdit = false; R.noPerm = await invSendEmail(i);
          R.posts = ev.filter(function(e){ return e.indexOf('post:') === 0; }).length;""")
        assert r["second"] == {"busy": True} and r["noPerm"] == {"refused": "email_refused_perm"} and r["posts"] == 1


class TestInvoiceText:
    def test_from_the_card_without_a_link_this_tap_only_gets_it_ready(self, page):
        r = _run(page, """var i = inv();
          R.out = await invSendText(i, { card: true, inTap: true });
          R.status = i.status; R.navs = navs.length; R.token = i.public_token;""")
        assert r["out"] == {"needsTap": True} and r["status"] == "draft" and r["navs"] == 0 and r["token"] == "tok"

    def test_with_the_link_messages_opens_inside_the_tap(self, page):
        r = _run(page, """var i = inv({ public_token: 'tok' });
          var p = invSendText(i, { card: true, inTap: true });
          R.navsInTap = navs.slice(); R.out = await p; R.status = i.status;""")
        assert len(r["navsInTap"]) == 1 and r["navsInTap"][0].startswith("sms:5125550142?body=")
        assert r["out"] == {"opened": True, "to": "(512) 555-0142"} and r["status"] == "sent"

    def test_a_link_that_cannot_be_had_is_a_failure(self, page):
        r = _run(page, """ready = false; var i = inv();
          R.out = await invSendText(i, { card: true, inTap: true }); R.status = i.status;""")
        assert r["out"] == {"failed": "unsaved"} and r["status"] == "draft"


class TestQuoteEmail:
    def test_marked_before_it_goes_and_counted_once_it_went(self, page):
        r = _run(page, """var q = qt(); R.out = await qtSend(q, 'email');
          R.status = q.status; R.sentAt = !!q.sentAt; R.miles = miles; R.ev = ev;""")
        assert r["out"] == {"ok": True, "to": "stored@x.com"} and r["status"] == "awaiting-response" and r["sentAt"]
        assert r["miles"] == 1
        assert r["ev"].index("saveQt:awaiting-response") < next(n for n, e in enumerate(r["ev"]) if e.startswith("post:/api/email/quote"))
        assert 'post:/api/email/quote:{"quote":{"id":"Q1"}}' in r["ev"]

    @pytest.mark.parametrize("card, setup", [(False, "answer = { __failed: true, status: 404 };"),
                                             (True, "answer = { __failed: true, status: 404 };"),
                                             (True, "answer = { __failed: true, status: 502 };"), (True, "settled = false;")])
    def test_not_sent_takes_the_mark_back(self, page, card, setup):
        r = _run(page, setup + """var q = qt({ sentAt: '2026-11-01T00:00:00Z', status: 'changes-requested' });
          R.out = await qtSend(q, 'email', """ + ("{ card: true }" if card else "{}") + """);
          R.status = q.status; R.sentAt = q.sentAt; R.mailApp = mailApp; R.miles = miles;""")
        assert r["status"] == "changes-requested" and r["sentAt"] == "2026-11-01T00:00:00Z"
        assert r["mailApp"] == 0 and r["miles"] == 0

    def test_your_own_button_falls_back_to_the_mail_app_and_keeps_the_mark(self, page):
        r = _run(page, """answer = null; var q = qt(); R.out = await qtSend(q, 'email');
          R.status = q.status; R.mailApp = mailApp; R.miles = miles;""")
        assert r["out"] == {"fallback": True} and r["status"] == "awaiting-response" and r["mailApp"] == 1 and r["miles"] == 1

    @pytest.mark.parametrize("answer", ["null", "{ __failed: true, status: 500 }"])
    def test_from_the_card_an_email_that_may_have_gone_keeps_its_mark(self, page, answer):
        # the link in an email that went must keep working (review F1)
        r = _run(page, "answer = " + answer + """; var q = qt();
          R.out = await qtSend(q, 'email', { card: true }); R.status = q.status;""")
        assert r["out"] == {"unknown": True} and r["status"] == "awaiting-response"

    def test_a_take_back_leaves_a_quote_that_changed_meanwhile(self, page):
        r = _run(page, """answer = { __failed: true, status: 404 };
          var q = qt(); onPost = function() { q.status = 'approved'; };
          R.out = await qtSend(q, 'email', { card: true }); R.status = q.status;""")
        assert r["status"] == "approved"

    @pytest.mark.parametrize("status", ["approved", "converted"])
    def test_an_approved_quote_keeps_its_status_when_sent_again(self, page, status):
        r = _run(page, "var q = qt({ status: '" + status + """' }); R.out = await qtSend(q, 'email');
          R.status = q.status; R.sentAt = q.sentAt || null;""")
        assert r["out"]["ok"] and r["status"] == status and r["sentAt"] is None


class TestQuoteText:
    def test_from_the_card_without_a_link_the_first_tap_gets_it_and_the_next_opens_messages(self, page):
        r = _run(page, """var q = qt();
          R.first = await qtSend(q, 'text', { card: true, inTap: true });
          R.afterFirst = { status: q.status, navs: navs.length, token: q.public_token };
          var p = qtSend(q, 'text', { card: true, inTap: true });
          R.navsInTap = navs.slice(); R.statusInTap = q.status; R.second = await p;""")
        assert r["first"] == {"needsTap": True}
        # nothing is marked before Messages opens (review F2)
        assert r["afterFirst"] == {"status": "draft", "navs": 0, "token": "qtok"}
        assert len(r["navsInTap"]) == 1 and r["navsInTap"][0].startswith("sms:5125550142?body=")
        assert r["statusInTap"] == "awaiting-response"
        assert r["second"] == {"opened": True, "to": "(512) 555-0142"}

    def test_the_text_carries_the_quotes_link(self, page):
        r = _run(page, """var q = qt({ status: 'awaiting-response', public_token: 'abc' });
          await qtSend(q, 'text'); R.body = decodeURIComponent(navs[0].split('?body=')[1]);""")
        assert "q_view_online\nhttps://app.example/quote.html?token=abc" in r["body"]

    def test_when_it_cannot_be_made_ready_nothing_is_marked(self, page):
        r = _run(page, """settled = false; var q = qt();
          R.out = await qtSend(q, 'text', { card: true, inTap: true }); R.status = q.status; R.sentAt = q.sentAt || null;""")
        assert r["out"] == {"failed": "unsaved"} and r["status"] == "draft" and r["sentAt"] is None

    def test_no_phone_copies_the_message_and_marks_nothing(self, page):
        r = _run(page, """var q = qt({ client: { email: 'd@x.com' } });
          R.out = await qtSend(q, 'text'); await wait(10); R.status = q.status; R.ev = ev;""")
        assert r["out"] == {"copied": True} and r["status"] == "draft" and "copied" in r["ev"]


