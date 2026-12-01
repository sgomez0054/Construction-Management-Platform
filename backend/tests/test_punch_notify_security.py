"""
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import auth
import main

USER = "aaaaaaaa-0000-0000-0000-0000000000c4"
ORG = {"id": "org-c4", "owner_user_id": "someone-else", "plan": "pro", "stripe_subscription_status": "active"}
P = "org-org-c4/punch-files"


class _Q:
    def __init__(self):
        self.data = []

    def select(self, *a, **k): return self
    def eq(self, *a, **k): return self
    def execute(self): return self


class _Bucket:
    def __init__(self, log):
        self.log = log

    def download(self, path):
        self.log.append(path)
        return b"\x89PNG fake"


class _Storage:
    def __init__(self, log):
        self.log = log

    def from_(self, bucket):
        assert bucket == "punch-files"
        return _Bucket(self.log)


class _DB:
    def __init__(self, log):
        self.storage = _Storage(log)

    def table(self, name):
        return _Q()


class _Mail:
    sent: list = []

    def __init__(self, *a, **k): pass
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False

    async def post(self, url, json=None, **k):
        _Mail.sent.append(json or {})
        return httpx.Response(200, json={"id": "em_1"}, request=httpx.Request("POST", url))


@pytest.fixture()
def env(monkeypatch):
    was = main.limiter.enabled
    main.limiter.enabled = False
    log: list = []
    monkeypatch.setattr(main, "get_db", lambda: _DB(log))
    monkeypatch.setattr(main, "_resolve_resend_config", lambda s: ("re_test", "noreply@example.com", False))
    monkeypatch.setattr(httpx, "AsyncClient", _Mail)
    _Mail.sent = []
    state = {"perms": {"jobs": {"view": True}}, "job_visible": True, "log": log}
    monkeypatch.setattr(main, "_member_permissions", lambda uid, org: state["perms"])

    def one(table, rid, uid, org_id, *a, **k):
        if not state["job_visible"]:
            raise HTTPException(status_code=404, detail="Not found")
        return {"id": rid, "data": {}}
    monkeypatch.setattr(main, "_get_one_org_aware", one)
    main.app.dependency_overrides[auth.get_current_user_id] = lambda: USER
    main.app.dependency_overrides[main.get_caller_org] = lambda: ORG
    state["client"] = TestClient(main.app, raise_server_exceptions=False)
    yield state
    main.app.dependency_overrides.clear()
    main.limiter.enabled = was


def _send(env, paths, job_id="job1"):
    body = {"to_email": "sub@example.com", "item": {"description": "Paint"}, "job_title": "Smith",
            "attachments": [{"file_id": "f%d" % i, "name": "a.jpg", "mime": "image/jpeg", "storage_path": p} for i, p in enumerate(paths)]}
    if job_id is not None:
        body["job_id"] = job_id
    return env["client"].post("/api/punch/notify", json=body)


class TestPaths:
    def test_a_file_of_this_job_is_sent(self, env):
        r = _send(env, [f"{P}/job1/it1/f1/photo.jpg"])
        assert r.status_code == 200, r.text
        assert env["log"] == [f"{P}/job1/it1/f1/photo.jpg"]

    @pytest.mark.parametrize("path", [
        f"{P}/../../org-other/punch-files/j/i/f/w9.pdf",
        f"{P}/job1/it1/f1/../../../../org-other/x",
        f"{P}/job1/it1/f1/%2e%2e",
        f"{P}/job1/it1/f1/..",
        f"{P}/job1/it1/f1",
        f"{P}/job1/it1/f1/a/b",
        "org-org-other/punch-files/job1/it1/f1/a.jpg",
        f"/{P}/job1/it1/f1/a.jpg",
        f"{P}/job1/it1/f1/a\\b",
        f"{P}//job1/it1/f1/a.jpg",
    ])
    def test_any_other_shape_is_never_fetched(self, env, path):
        r = _send(env, [path])
        assert r.status_code == 200, r.text
        assert env["log"] == [], "a refused path must never reach storage"

    def test_a_file_of_another_job_is_not_sent(self, env):
        _send(env, [f"{P}/job2/it1/f1/photo.jpg"], job_id="job1")
        assert env["log"] == []

    def test_a_page_from_before_the_fix_still_sends_files_of_the_right_shape(self, env):
        r = _send(env, [f"{P}/job1/it1/f1/foto_baño.jpg"], job_id=None)
        assert r.status_code == 200 and env["log"] == [f"{P}/job1/it1/f1/foto_baño.jpg"]


class TestWhoMaySend:
    def test_no_jobs_view_is_refused_before_anything(self, env):
        env["perms"] = {"jobs": {"view": False}}
        r = _send(env, [f"{P}/job1/it1/f1/photo.jpg"])
        assert r.status_code == 403
        assert env["log"] == [] and _Mail.sent == []

    def test_a_job_the_person_cannot_see_is_a_404(self, env):
        env["job_visible"] = False
        r = _send(env, [f"{P}/job1/it1/f1/photo.jpg"])
        assert r.status_code == 404
        assert env["log"] == [] and _Mail.sent == []

    def test_an_unsafe_job_id_is_refused(self, env):
        r = _send(env, [f"{P}/job1/it1/f1/photo.jpg"], job_id="../x")
        assert r.status_code in (400, 422)
        assert env["log"] == []


def test_the_app_sends_the_job_id():
    dash = (Path(__file__).resolve().parents[2] / "dashboard.html").read_text(encoding="utf-8")
    i = dash.index("apiCall('POST', '/api/punch/notify', body)")
    assert "job_id:      job.id || ''," in dash[i - 900:i]
