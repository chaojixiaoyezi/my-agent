"""W12 运行索引写锁只覆盖 SQL 和依赖当前行的判定。"""
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from json import dumps as json_string
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.subagents.models import SubAgentTask
from agent_py_agent.agent.subagents.services.persistence import run_index


def _task(workspace):
    return SubAgentTask(
        id="run-w12", goal="fixture", thought="", plan=[], status="RUNNING",
        parent_id="parent", root_id="root", agent_name="agent-d2-worker-17", role="worker",
        task_dir=str(workspace / "scratch"), created_at=11, updated_at=17,
        task_workspace_dir=str(workspace), agent_run_workspace_dir=str(workspace / "scratch"),
        allowed_write_roots=["/safe/", str(workspace / "scratch"), "/safe"],
        attributes={
            run_index.CONVERSATION_REQUEST_ID_ATTR: "request",
            "conversation_task_id": "conversation",
            "conversation_thread_id": "thread",
            "audit_run_epoch": "7",
            "work_scope_key": "工作",
            "allowed_skills": ["例"],
        },
        context_packs=[
            {"contract": {"schema": "subagent_repair_contract.v1", "kind": "repair",
                          "failed_run_ids": ["z", "a"], "target_artifact_refs": ["/report/"]}},
            {"contract": {"schema": "subagent_idempotency_contract.v1", "kind": "work",
                          "key": "once", "scope_refs": ["/safe/"]}},
        ],
    )


@pytest.mark.parametrize("operation", ["pending", "upsert", "backfill", "portable_backfill"])
def test_encoders_run_before_immediate_transaction(tmp_path, monkeypatch, operation):
    task = _task(tmp_path)
    if operation in {"backfill", "portable_backfill"}:
        # 旧目录先于索引出现，初始化才会将它纳入待迁移库存。
        run_dir = tmp_path / task.id
        run_dir.mkdir(mode=0o700)
        (run_dir / "task.json").write_text("{}", encoding="utf-8")
    index = run_index.SubagentRunIndex(tmp_path)
    original_transaction = index._tracked_transaction
    original_dumps = run_index.json.dumps
    in_write = False
    encoder_locations = []

    @contextmanager
    def tracked_transaction(*, immediate):
        nonlocal in_write
        with original_transaction(immediate=immediate) as db:
            assert not immediate or db.in_transaction
            in_write = immediate
            try:
                yield db
            finally:
                in_write = False

    def dumps(*args, **kwargs):
        encoder_locations.append(in_write)
        return original_dumps(*args, **kwargs)

    monkeypatch.setattr(index, "_tracked_transaction", tracked_transaction)
    monkeypatch.setattr(run_index, "json", SimpleNamespace(dumps=dumps))
    if operation == "pending":
        index.mark_pending(task.id, task=task)
    elif operation == "upsert":
        index.upsert(task)
    else:
        if operation == "portable_backfill":
            monkeypatch.setattr(run_index.nofollow_fs, "_supports_dir_fd", lambda: False)
        result = index.backfill(lambda run_id: task)
        assert result["loaded"] == 1
        assert result["errors"] == []
    assert encoder_locations
    assert not any(encoder_locations)


def test_write_projection_matches_baseline_rows(tmp_path):
    index = run_index.SubagentRunIndex(tmp_path)
    task = _task(tmp_path)
    index.mark_pending(task.id, task=task)
    with index.committed() as db:
        run_id, recovery, published = db.execute("SELECT * FROM pending_commits").fetchone()
    expected_recovery = (
        f'{{"agent_run_workspace_dir":{json_string(task.agent_run_workspace_dir)},'
        f'"created_at":11,"id":"run-w12","scope":{{"lineage_ids":["conversation","parent","root","run-w12"],'
        f'"parent_id":"parent","request_key":"request"}},"task_dir":{json_string(task.task_dir)},'
        f'"task_workspace_dir":{json_string(task.task_workspace_dir)}}}'
    )
    assert (run_id, recovery.encode(), published) == (task.id, expected_recovery.encode(), 0)

    index.upsert(task)
    with index.committed() as db:
        assert db.execute("SELECT * FROM runs").fetchall() == [(task.id, 1, 7, 17.0, 0)]
        assert db.execute("SELECT * FROM run_lookup").fetchall() == [(task.id, "parent", 1)]
        assert db.execute("SELECT * FROM system_names").fetchall() == [(task.id, "parent", 2, "17")]
        assert db.execute("SELECT * FROM membership ORDER BY kind,scope_id").fetchall() == [
            ("conversation", "lineage", task.id), ("parent", "lineage", task.id),
            ("root", "lineage", task.id), (task.id, "lineage", task.id),
            ("request", "request", task.id), ("RUNNING", "status", task.id), ("thread", "thread", task.id),
        ]
        rows = db.execute("SELECT * FROM reusable ORDER BY kind").fetchall()
        assert rows == [
            ("idempotency", '["subagent_idempotency_contract.v1","work","once",["/safe"]]',
             "parent", "root", "worker", '["/safe"]', '["system"]', task.id, 17.0),
            ("repair", '["subagent_repair_contract.v1","repair",["a","z"],["/report"],[]]',
             "parent", "root", "worker", '["/safe"]', '["system"]', task.id, 17.0),
            ("work", r'"\u5de5\u4f5c"', "parent", "root", "worker", '["/safe"]', '["system"]', task.id, 17.0),
        ]
        skill_digest = sha256(br'{"allowed_skills":["\u4f8b"]}').hexdigest()
        assert db.execute("SELECT * FROM skill_reference_fingerprints").fetchall() == [(task.id, skill_digest)]
        assert db.execute("SELECT * FROM pending_commits").fetchall() == []

    index.upsert(replace(task, status="DONE", updated_at=19))
    with index.committed() as db:
        assert db.execute("SELECT * FROM runs").fetchall() == [(task.id, 0, 7, 19.0, 0)]
        assert db.execute("SELECT * FROM run_lookup").fetchall() == [(task.id, "parent", 0)]
        assert db.execute("SELECT * FROM skill_reference_fingerprints").fetchall() == []


def test_identical_projection_and_duplicate_pending_do_not_rewrite_rows(tmp_path):
    index = run_index.SubagentRunIndex(tmp_path)
    task = _task(tmp_path)
    index.upsert(task)

    with index.connect(write=True) as db:
        before = db.total_changes
        index.upsert(task, connection=db)
        assert db.total_changes == before

    index.mark_pending(task.id, task=task)
    with index.committed() as db:
        pending = db.execute(
            "SELECT active,updated,pending FROM runs WHERE run_id=?", (task.id,),
        ).fetchone()
        recovery = db.execute(
            "SELECT recovery,was_published FROM pending_commits WHERE run_id=?", (task.id,),
        ).fetchone()
    index.mark_pending(task.id, task=task)
    with index.committed() as db:
        assert db.execute("SELECT active,updated,pending FROM runs WHERE run_id=?", (task.id,)).fetchone() == pending
        assert db.execute("SELECT recovery,was_published FROM pending_commits WHERE run_id=?", (task.id,)).fetchone() == recovery
    assert pending == (1, 17.0, 1) and recovery[1] == 1


def test_status_transition_preserves_unchanged_membership_rows(tmp_path):
    index = run_index.SubagentRunIndex(tmp_path)
    task = _task(tmp_path)
    index.upsert(task)
    with index.committed() as db:
        planned = db.execute(
            "SELECT rowid, scope_id, kind FROM membership WHERE run_id=? AND kind!='status'", (task.id,),
        ).fetchall()
    index.upsert(replace(task, status="PENDING"))
    with index.committed() as db:
        assert db.execute(
            "SELECT rowid, scope_id, kind FROM membership WHERE run_id=? AND kind!='status'", (task.id,),
        ).fetchall() == planned
        assert db.execute(
            "SELECT scope_id FROM membership WHERE run_id=? AND kind='status'", (task.id,),
        ).fetchall() == [("PENDING",)]
