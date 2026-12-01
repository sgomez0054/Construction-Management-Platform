"""
"""
from task_merge import merge_groups

A, B = "userA", "userB"


def _run(incoming, stored, lead=False, owners=None):
    st = {g["id"]: g for g in stored}
    return merge_groups(incoming, st, owners or {g["id"]: B for g in stored}, A, lead, now_ms=9999)


def _ids(group):
    return [t["id"] for t in group["tasks"]]


def test_teammates_editing_different_tasks_both_survive():
    m, _ = _run([{"id": "g1", "_del": [], "tasks": [{"id": "t1", "name": "A2", "_mt": 200}, {"id": "t2", "name": "B", "_mt": 100}]}],
                [{"id": "g1", "tasks": [{"id": "t1", "name": "A", "_mt": 100}, {"id": "t2", "name": "B2", "_mt": 150}]}])
    assert {t["id"]: t["name"] for t in m[0]["tasks"]} == {"t1": "A2", "t2": "B2"}


def test_non_lead_cannot_delete_a_teammates_task():
    m, d = _run([{"id": "g1", "_del": ["t1"], "tasks": []}], [{"id": "g1", "tasks": [{"id": "t1", "createdBy": B}]}])
    assert _ids(m[0]) == ["t1"] and d == [{"group": "g1", "task": "t1"}]


def test_lead_and_creator_can_delete():
    m, d = _run([{"id": "g1", "_del": ["t1"], "tasks": []}], [{"id": "g1", "tasks": [{"id": "t1", "createdBy": B}]}], lead=True)
    assert m[0]["tasks"] == [] and d == []
    m, d = _run([{"id": "g1", "_del": ["t1"], "tasks": []}], [{"id": "g1", "tasks": [{"id": "t1", "createdBy": A}]}])
    assert m[0]["tasks"] == [] and "t1" in m[0]["_gone"]


def test_creator_is_server_owned():
    m, _ = _run([{"id": "g1", "_del": [], "tasks": [{"id": "t9", "createdBy": B}]}], [{"id": "g1", "tasks": []}])
    assert m[0]["tasks"][0]["createdBy"] == A
    m, _ = _run([{"id": "g1", "_del": [], "createdBy": A, "tasks": []}], [{"id": "g1", "tasks": []}], owners={"g1": B})
    assert m[0]["createdBy"] == B


def test_stale_copy_stays_deleted_but_undo_restores():
    m, _ = _run([{"id": "g1", "_del": [], "tasks": [{"id": "t1", "_mt": 500}]}], [{"id": "g1", "tasks": [], "_gone": {"t1": 1000}}])
    assert m[0]["tasks"] == []
    m, _ = _run([{"id": "g1", "_del": [], "tasks": [{"id": "t1", "_mt": 2000}]}], [{"id": "g1", "tasks": [], "_gone": {"t1": 1000}}])
    assert _ids(m[0]) == ["t1"] and "t1" not in m[0].get("_gone", {})


def test_moving_a_legacy_task_never_makes_the_mover_its_creator():
    m, d = _run([{"id": "g1", "_del": ["t1"], "tasks": []}, {"id": "g2", "_del": [], "tasks": [{"id": "t1"}]}],
                [{"id": "g1", "tasks": [{"id": "t1"}]}, {"id": "g2", "tasks": []}])
    assert d == [] and m[0]["tasks"] == [] and "createdBy" not in m[1]["tasks"][0]


def test_task_i_never_saw_is_kept():
    m, _ = _run([{"id": "g1", "_del": [], "tasks": []}], [{"id": "g1", "tasks": [{"id": "tX", "createdBy": B}]}])
    assert _ids(m[0]) == ["tX"]


def test_leaving_out_del_does_not_bypass_the_rule():
    # No _del key: omissions count as deletions, under the same rule.
    m, d = _run([{"id": "g1", "tasks": []}], [{"id": "g1", "tasks": [{"id": "t1", "createdBy": B}, {"id": "t2", "createdBy": A}]}])
    assert _ids(m[0]) == ["t1"] and d == [{"group": "g1", "task": "t1"}]
