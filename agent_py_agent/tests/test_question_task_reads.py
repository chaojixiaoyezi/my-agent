"""运行树和遥测在同一事务使用刚读过的任务头。"""
from contextlib import closing
from dataclasses import replace

import pytest

from agent_py_agent.agent.observability import task_call_retention as pack
from agent_py_agent.agent.observability.task_call_inspector import TaskCallInspector
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.run_creation import RunCreation, _task_tree
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.storage_lanes import StorageLaneBudget, StorageLaneRequest
from agent_py_agent.tests.test_hist_question import _finished_runs, _runtime_db, _sql_work


@pytest.mark.parametrize("n", [4500, 45000])
def test_task_registration_and_telemetry_read_once(tmp_path, n):
    with _runtime_db(tmp_path / "runtime.db") as (_, db):
        _finished_runs(db, n)
        db.execute("INSERT INTO telemetry_task_calls "
                   "SELECT task_id,'s',1,1,'digest','name',1,1,owner_id,'done','manual',1,1,0 FROM tasks")
        db.execute("INSERT INTO telemetry_rounds "
                   "SELECT task_id,'generation',0,1,1,10,'s',1,1,'digest','name',1,1 FROM tasks")
        request = RunCreation("local/main", "run", "main", "running", {}, conversation_task_id="new", thread_id="t")
        statements = []
        db.set_trace_callback(statements.append)
        _task_tree(db, request, 1)
        _task_tree(db, request, 2)
        db.set_trace_callback(None)
        reads = [q for q in statements if q.startswith("SELECT")]
        print("task reads", n, len(reads))
        assert not reads
        assert db.execute("SELECT created_at FROM tasks WHERE task_id='new'").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM task_runs WHERE task_id='new'").fetchone()[0] == 2
        index = pack._RuntimePackIndex(db)
        row = {"task_id": "task-1", "owner_id": "local/main"}
        pointer = ("s", 2, 3, "new", "name", 2, 2)
        statements.clear()
        db.set_trace_callback(statements.append)
        with closing(pack._RuntimeSegmentWrite(tmp_path, db)) as writer:
            pack.append_task_rounds(tmp_path, row, [], writer, period="day", max_bytes=pack.SEGMENT_BYTES)
            writer.flush()
        db.set_trace_callback(None)
        assert sum("AS head_progress" in sql for sql in statements) == 1
        current = pack._indexed_head(index, "task-1")["sha256"]
        pack._index_metadata(index, row, ("s", 0, 1, "old", "name", 1, 1))
        assert pack._indexed_head(index, "task-1")["sha256"] == current != "digest"
        with _sql_work(db) as work:
            pack._index_rounds(index, "task-1", "generation", 10, 2, 2, 5, pointer)
        assert work[0] < 250
        assert pack._incomplete_rounds(index, dict(row, _rounds={"generation": "generation", "stamp": [0, 0, 15]})) is False


@pytest.mark.parametrize("owner", ["local/main", "providers/feishu/users/reader"])
@pytest.mark.parametrize("n", [4500, 45000])
def test_retirement_rechecks_head_under_write_lock(tmp_path, monkeypatch, owner, n):
    root = tmp_path / "owners" / owner
    root.mkdir(parents=True)
    home = replace(home_paths(tmp_path), owner_home_dir=root, owner_id=owner, owner_retention_json=root / "retention.json")
    with _runtime_db(root / "runtime.db") as (_, db):
        _finished_runs(db, n)
        db.execute("UPDATE tasks SET owner_id=?", (owner,))
        run = db.execute("SELECT run_id FROM agent_runs JOIN task_runs USING(task_run_id) WHERE task_id='task-2'").fetchone()[0]
    with kept_files.writable_process_scope():
        inspector = TaskCallInspector(root, owner_id=owner)
        inspector.upsert_task_call(dict(task_id="task-2", started_at=1, root_run_id=run))
        inspector.append_round("task-2", dict(round_id="first"), include_rounds=False)
        inspector.complete_task_call("task-2", "succeeded", ended_at=2)
        request = StorageLaneRequest("task_call_telemetry", home, pack.time.time() + 400 * 86400, {},
                                     StorageLaneBudget(10, 1024 * 1024, None), False, False, None, None)
        policy, _ = pack._policy(home)

        def retire(req):
            result = dict(cursor={}, deleted_items=0, protected=0)
            return pack._maintain_packed(req, root, policy, result)

        def change_before_lock(operation):
            inspector.complete_task_call("task-2", "succeeded", ended_at=3)
            return operation()

        def reopen_before_lock(operation):
            with kept_files.transaction(root, scope="user") as db:
                db.execute("UPDATE task_runs SET closed_at=0 WHERE task_id='task-2'")
            return operation()

        assert not pack._canonical_terminal(home, dict(task_id="task-2", root_run_id=run, owner_id="other"))
        assert retire(replace(request, commit=reopen_before_lock))["deleted_items"] == 0
        with kept_files.transaction(root, scope="user") as db:
            db.execute("UPDATE task_runs SET closed_at=updated_at WHERE task_id='task-2'")
        assert retire(replace(request, commit=change_before_lock))["deleted_items"] == 0
        assert inspector.get_task_call("task-2")["rounds"] == [dict(round_id="first")]
        calls = []
        reads = []
        original = pack._indexed_head
        connection = RuntimeRepository._runtime_connection

        def counted(index, task_id):
            calls.append(task_id)
            return original(index, task_id)

        def borrow(repo, **options):
            if repo.read_only:
                reads.append(repo.db_path)
            return connection(repo, **options)

        with monkeypatch.context() as watch:
            watch.setattr(pack, "_indexed_head", counted)
            watch.setattr(RuntimeRepository, "_runtime_connection", borrow)
            assert retire(request)["deleted_items"] == 1
        print("retire", owner, n, len(calls), len(reads))
        assert calls == ["task-2"]
        assert reads == [root / "runtime.db"] * 2
        assert inspector.get_task_call("task-2")["rounds_coverage"]["reason"] == "task_rounds_retired"
