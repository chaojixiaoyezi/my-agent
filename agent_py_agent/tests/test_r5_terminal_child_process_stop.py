"""R5 回归：业务已终态子代理仍持活受管进程时必须被选入停止清单并物理清理，且补齐 pending attempt 查询。"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import time
from contextlib import ExitStack
from dataclasses import asdict
from pathlib import Path

import pytest

from agent_py_agent.agent.common.subprocess_admission import occupied_runner_attempt_run_ids
from agent_py_agent.agent.concurrency.interrupt import registered_runner_attempt_run_ids
from agent_py_agent.agent.core import SimpleAgent, _prepare_stop_selection_scope
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.runtime_db.operations import ATTEMPT_STATUS_PENDING
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.subagents.cancellation import cleanup_subagent_stops
from agent_py_agent.agent.tooling.background_process_launch import start_background_process
from agent_py_agent.agent.tooling.process_registry import (
    _process_instance_terminated,
    capture_process_birth_token,
)
from agent_py_agent.agent.tooling.process_scope import ProcessAccessScope, ProcessExecutionScope
from agent_py_agent.agent.tooling.process_session_cleanup import stop_process_session
from agent_py_agent.agent.tooling.process_session_records import LEGACY_PROCESS_SESSION_SCHEMA
from agent_py_agent.agent.tooling.process_session_store import (
    ProcessSessionStore,
    process_session_store_root,
)
from agent_py_agent.tests._managed_process_harness import managed_request
from agent_py_agent.tests.test_process_session_store import _reservation
from agent_py_agent.tests.test_r5_runner_freeze_active_window import _bulk_seed_exited_runs_in_index


@pytest.fixture(autouse=True)
def _retire_test_sqlite_connections():
    yield
    sqlite_pool.retire_idle_connections(now=float("inf"))


def _build_agent_with_task(tmp_path: Path, *, name: str = "home", task_id: str = "task"):
    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            my_agent_home=str(tmp_path / name),
            gateway_per_user_owner_scoping=False,
        ),
        tmp_path,
    )
    thread = agent.conversation_store.threads.get_or_create(
        {
            "canonical_user_id": "tester",
            "channel": "chat",
            "channel_conversation_id": f"session-{name}",
            "channel_user_id": "tester",
        }
    )
    agent.conversation_store.tasks.bind(
        {"thread_id": thread.thread_id, "task_id": task_id, "goal": "停止测试", "status": "active"}
    )
    repo = agent.subagents.runtime_db
    root_record = repo.record_run_creation(
        owner_id=agent.home_paths.owner_id,
        conversation_task_id=task_id,
        run_id="main",
        thread_id=thread.thread_id,
        role="main",
    )
    owner_home = str(Path(str(agent.home_paths.owner_home_dir)).expanduser().resolve(strict=False))
    store = ProcessSessionStore(process_session_store_root(owner_home, owner_home))
    return agent, thread, root_record, owner_home, store


def _create_settled_child(agent: SimpleAgent, *, root_id: str, child_status: str, ended_at: float = 200.0):
    manager = agent.subagents
    child = manager.create_run(
        goal=f"已终态子代理-{child_status}",
        parent_id=root_id,
        root_id=root_id,
        depth=1,
        role="worker",
    )
    prepared = manager.lifecycle.prepare_runner_attempt(child.id)
    attempt_id = prepared.runner_active_attempt_id
    repo = manager.runtime_db
    run_row = repo.agent_run_for_run_id(child.id)
    assert run_row is not None
    db_status = "done" if child_status == "DONE" else "failed"
    settled = repo.settle_agent_run(
        agent_run_id=str(run_row["agent_run_id"]),
        attempt_id=str(run_row["current_attempt_id"]),
        status=db_status,
        now=ended_at,
    )
    assert settled["settled"] is True, settled

    def finish(task):
        task.status = child_status
        task.runner_active_attempt_id = ""
        task.runner_last_attempt_at = ended_at - 10.0
        task.ended_at = ended_at
        task.attributes = dict(task.attributes or {})
        task.attributes["runner_session"] = {
            "schema_version": "runner_session_pool.v1",
            "run_id": child.id,
            "attempt_id": attempt_id,
            "session_id": f"sess-{child.id}",
            "status": "completed" if child_status == "DONE" else "failed",
            "started_at": ended_at - 10.0,
            "ended_at": ended_at,
            "heartbeat_at": ended_at,
            "worker_pid": 1,
            "in_process": True,
        }

    settled_task = manager.mutate(child.id, finish)
    return settled_task, attempt_id


def _assert_child_removed_from_other_active_sources(agent: SimpleAgent, child_id: str, root_id: str) -> None:
    assert child_id not in occupied_runner_attempt_run_ids()
    assert child_id not in registered_runner_attempt_run_ids()
    db_open, _ = agent.subagents.runtime_db.open_subagent_attempt_run_ids()
    assert child_id not in db_open
    with agent.subagents.persistence.run_index.committed() as db:
        row = db.execute(
            "SELECT stop_open FROM stop_obligations WHERE run_id=? AND scope_id=? AND kind='lineage'",
            (child_id, root_id),
        ).fetchone()
    assert row == (0,)


def _spawn_sleeper() -> tuple[subprocess.Popen, str]:
    proc = subprocess.Popen(
        [sys.executable, "-u", "-c", "import time; time.sleep(60)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=os.name != "nt",
    )
    birth = capture_process_birth_token(proc.pid)
    assert birth
    return proc, birth


@pytest.mark.parametrize("child_status", ["DONE", "FAILED"])
@pytest.mark.parametrize("process_status", ["starting", "running", "unknown"])
def test_settled_child_with_live_managed_process_stops_cleanly_and_kills_physical_process(
    tmp_path: Path, child_status: str, process_status: str
):
    agent, thread, _root_record, owner_home, store = _build_agent_with_task(tmp_path)
    child, attempt_id = _create_settled_child(agent, root_id="task", child_status=child_status)
    _assert_child_removed_from_other_active_sources(agent, child.id, "task")

    scope = ProcessExecutionScope(owner_home, thread.thread_id, "task", child.id, attempt_id)
    access = ProcessAccessScope(agent.home_paths.owner_id, thread.thread_id, owner_home)

    with ExitStack() as stack:
        session_id = ""
        physical_targets: list[tuple[int, str]] = []

        if process_status == "starting":
            proc, birth = _spawn_sleeper()

            def _cleanup_proc():
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=5)

            stack.callback(_cleanup_proc)
            session_id = "bg-child-starting"
            record = _reservation(
                session_id,
                execution_scope=asdict(scope),
                access_scope=asdict(access),
                pid=proc.pid,
                pid_birth_token=birth,
                status="starting",
            )
            store.write(record)
            physical_targets.append((proc.pid, birth))
        else:
            request = managed_request(
                tmp_path / "cmd",
                access_scope=access,
                execution_scope=scope,
                store_root=store.root,
            )
            hosted = start_background_process(request, startup_timeout_seconds=8)

            def _cleanup_hosted():
                if hosted.process.poll() is None:
                    stop_process_session(store, hosted.record, host_process=hosted.process)
                hosted.process.wait(timeout=10)

            stack.callback(_cleanup_hosted)
            session_id = str(hosted.record["session_id"])
            physical_targets.append((int(hosted.record["pid"]), str(hosted.record["pid_birth_token"])))
            physical_targets.append((int(hosted.record["child_pid"]), str(hosted.record["child_pid_birth_token"])))
            if process_status == "unknown":
                written = store.write({**hosted.record, "status": "unknown"})
                assert written["status"] == "unknown"

        batch = agent.prepare_request_subagent_stop("task", reason="conversation_user_stop")
        assert not batch.unconfirmed, batch
        assert [stop.report["run_id"] for stop in batch.stops] == [child.id]
        result = cleanup_subagent_stops(batch)
        assert result["ok"] is True, result

        # 子代理原业务终态（DONE / FAILED）必须保留不被改写，同时托管进程必须被请求停止并物理终止。
        assert agent.subagents.load(child.id).status == child_status
        stopped_record = store.load(session_id).record
        assert stopped_record["stop_requested"] is True
        expected_status = "not_started" if process_status == "starting" else "killed"
        assert stopped_record["status"] == expected_status
        for pid, birth in physical_targets:
            assert _process_instance_terminated(pid, birth), (pid, birth)


def test_retained_terminal_and_activation_records_excluded_without_growing_stop_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    agent, thread, _root_record, owner_home, store = _build_agent_with_task(tmp_path)
    manager = agent.subagents
    _bulk_seed_exited_runs_in_index(manager.persistence.run_index, root_id="task", count=600, ended_at=50.0)

    child_live, att_live = _create_settled_child(agent, root_id="task", child_status="DONE", ended_at=150.0)
    child_retained_exited, att_ret_exited = _create_settled_child(
        agent, root_id="task", child_status="DONE", ended_at=151.0
    )
    child_retained_killed, att_ret_killed = _create_settled_child(
        agent, root_id="task", child_status="FAILED", ended_at=152.0
    )
    child_retained_not_started, att_ret_ns = _create_settled_child(
        agent, root_id="task", child_status="DONE", ended_at=153.0
    )
    child_finished_history, att_hist = _create_settled_child(
        agent, root_id="task", child_status="DONE", ended_at=154.0
    )
    for cid in (
        child_live.id,
        child_retained_exited.id,
        child_retained_killed.id,
        child_retained_not_started.id,
        child_finished_history.id,
    ):
        _assert_child_removed_from_other_active_sources(agent, cid, "task")

    access = asdict(ProcessAccessScope(agent.home_paths.owner_id, thread.thread_id, owner_home))
    # 1) 活跃目录中的三类保留终态记录（retain_until_consumed=True），不得被选入或阻塞停止。
    store.write(
        _reservation(
            "bg-retained-exited",
            execution_scope=asdict(ProcessExecutionScope(owner_home, thread.thread_id, "task", child_retained_exited.id, att_ret_exited)),
            access_scope=access,
            retain_until_consumed=True,
            pid=11111,
            pid_birth_token="birth-h-1",
            child_pid=11112,
            child_pid_birth_token="birth-c-1",
            child_launch_started=True,
            started_at=100.0,
            finished_at=110.0,
            exit_code=0,
            status="exited",
        )
    )
    store.write(
        _reservation(
            "bg-retained-killed",
            execution_scope=asdict(ProcessExecutionScope(owner_home, thread.thread_id, "task", child_retained_killed.id, att_ret_killed)),
            access_scope=access,
            retain_until_consumed=True,
            pid=11113,
            pid_birth_token="birth-h-2",
            child_pid=11114,
            child_pid_birth_token="birth-c-2",
            child_launch_started=True,
            started_at=100.0,
            finished_at=110.0,
            status="killed",
        )
    )
    store.write(
        _reservation(
            "bg-retained-not-started",
            execution_scope=asdict(ProcessExecutionScope(owner_home, thread.thread_id, "task", child_retained_not_started.id, att_ret_ns)),
            access_scope=access,
            retain_until_consumed=True,
            finished_at=110.0,
            status="not_started",
        )
    )

    # 2) 归档到 finished/ 目录的历史记录（且即使写成未终态），list_records 也不扫描 finished/。
    finished_store = ProcessSessionStore(store.root / "finished")
    finished_store.write(
        _reservation(
            "bg-finished-history",
            execution_scope=asdict(ProcessExecutionScope(owner_home, thread.thread_id, "task", child_finished_history.id, att_hist)),
            access_scope=access,
            finished_at=110.0,
            status="exited",
            pid=11115,
            pid_birth_token="birth-h-3",
            child_pid=11116,
            child_pid_birth_token="birth-c-3",
            child_launch_started=True,
            started_at=100.0,
            exit_code=0,
        )
    )

    # 3) 激活级共享资源记录（activation_scope != None），即便处于 running 也不得纳入任务停止。
    store.write(
        _reservation(
            "bg-activation-running",
            execution_scope=asdict(ProcessExecutionScope(owner_home=owner_home)),
            access_scope={"owner_id": agent.home_paths.owner_id, "conversation_id": "", "owner_home": owner_home},
            activation_scope={
                "owner_id": agent.home_paths.owner_id,
                "owner_home": owner_home,
                "plugin_id": "shared.plugin",
                "activation_id": "a" * 64,
            },
            pid=22221,
            pid_birth_token="birth-act-h",
            child_pid=22222,
            child_pid_birth_token="birth-act-c",
            child_launch_started=True,
            started_at=100.0,
            status="running",
        )
    )

    # 4) 旧 v1 记录（无 execution_scope）应被静默忽略，不阻塞停止。
    store.write(
        {
            "schema": LEGACY_PROCESS_SESSION_SCHEMA,
            "session_id": "bg-legacy-v1",
            "pid": 33331,
            "pid_birth_token": "birth-legacy",
            "started_at": 100.0,
            "status": "running",
            "access_scope": access,
        }
    )

    # 5) 唯一真正仍活的托管子进程（对应 DONE 子代理 child_live）。
    with ExitStack() as stack:
        request = managed_request(
            tmp_path / "cmd-live",
            access_scope=ProcessAccessScope(**access),
            execution_scope=ProcessExecutionScope(owner_home, thread.thread_id, "task", child_live.id, att_live),
            store_root=store.root,
        )
        hosted = start_background_process(request, startup_timeout_seconds=8)

        def _cleanup_hosted():
            if hosted.process.poll() is None:
                stop_process_session(store, hosted.record, host_process=hosted.process)
            hosted.process.wait(timeout=10)

        stack.callback(_cleanup_hosted)

        canonical_reads: list[str] = []
        orig_load = manager.list_runs_by_ids_report

        def track_reads(ids):
            canonical_reads.extend(ids)
            return orig_load(ids)

        monkeypatch.setattr(manager, "list_runs_by_ids_report", track_reads)

        # 同时验证 _prepare_stop_selection_scope 的 extra_run_ids 精准等于 {child_live.id}，没有把其余记录混入。
        with _prepare_stop_selection_scope(agent, ("task",)):
            selected_ids = agent.subagent_run_ids_for_request("task")
        assert selected_ids == [child_live.id]
        assert canonical_reads == [child_live.id]

        batch = agent.prepare_request_subagent_stop("task", reason="conversation_user_stop")
        assert [stop.report["run_id"] for stop in batch.stops] == [child_live.id]
        result = cleanup_subagent_stops(batch)
        assert result["ok"] is True, result

        assert store.load(str(hosted.record["session_id"])).record["stop_requested"] is True
        for ignored_id in (
            "bg-retained-exited",
            "bg-retained-killed",
            "bg-retained-not-started",
            "bg-activation-running",
        ):
            assert store.load(ignored_id).record["stop_requested"] is False


def test_activation_scoped_record_with_crafted_execution_run_id_still_excluded(tmp_path: Path):
    """即便缓存/列表条目意外带有 execution_scope.run_id，只要存在 activation_scope 就必须被排除。"""
    agent, thread, _root_record, owner_home, _store = _build_agent_with_task(tmp_path)
    child, attempt_id = _create_settled_child(agent, root_id="task", child_status="DONE")
    _assert_child_removed_from_other_active_sources(agent, child.id, "task")

    fake_records = [
        {
            "schema": "managed_process_session.v4",
            "session_id": "bg-act-with-run",
            "activation_scope": {
                "owner_id": agent.home_paths.owner_id,
                "owner_home": owner_home,
                "plugin_id": "demo",
                "activation_id": "b" * 64,
            },
            "status": "running",
            "execution_scope": {
                "owner_home": owner_home,
                "thread_id": thread.thread_id,
                "root_task_id": "task",
                "run_id": child.id,
                "attempt_id": attempt_id,
            },
        }
    ]
    store_root = process_session_store_root(owner_home, owner_home)
    store_root.mkdir(parents=True, exist_ok=True)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ProcessSessionStore, "list_records", lambda self, **_kw: (fake_records, []))
        with _prepare_stop_selection_scope(agent, ("task",)):
            assert agent.subagent_run_ids_for_request("task") == []


def test_owner_isolation_excludes_foreign_owner_process_records(tmp_path: Path):
    agent_a, thread_a, _root_a, owner_home_a, store_a = _build_agent_with_task(tmp_path, name="home-a")
    agent_b, thread_b, _root_b, owner_home_b, store_b = _build_agent_with_task(tmp_path, name="home-b")
    assert owner_home_a != owner_home_b

    child_a, att_a = _create_settled_child(agent_a, root_id="task", child_status="DONE")
    _assert_child_removed_from_other_active_sources(agent_a, child_a.id, "task")

    # 1) owner_b 自己的托管进程目录里放一个活进程（owner_home=owner_home_b）。
    # 2) 同时在 owner_a 的存储目录里伪造/混入一条 owner_home=owner_home_b 且 run_id=child_a.id 的记录，
    #    验证 _prepare_stop_selection_scope 会严格核对 execution_scope.owner_home == owner_home_a 并拒绝跨 owner 选中。
    store_b.write(
        _reservation(
            "bg-owner-b-own",
            execution_scope=asdict(ProcessExecutionScope(owner_home_b, thread_b.thread_id, "task", "foreign-run", "att-b")),
            access_scope={"owner_id": agent_b.home_paths.owner_id, "conversation_id": thread_b.thread_id, "owner_home": owner_home_b},
            status="running",
            pid=44441,
            pid_birth_token="birth-b-h",
            child_pid=44442,
            child_pid_birth_token="birth-b-c",
            child_launch_started=True,
            started_at=100.0,
        )
    )
    store_a.write(
        _reservation(
            "bg-foreign-in-a-store",
            execution_scope=asdict(ProcessExecutionScope(owner_home_b, thread_a.thread_id, "task", child_a.id, att_a)),
            access_scope={"owner_id": agent_a.home_paths.owner_id, "conversation_id": thread_a.thread_id, "owner_home": owner_home_b},
            status="running",
            pid=44443,
            pid_birth_token="birth-f-h",
            child_pid=44444,
            child_pid_birth_token="birth-f-c",
            child_launch_started=True,
            started_at=100.0,
        )
    )

    with _prepare_stop_selection_scope(agent_a, ("task",)):
        assert agent_a.subagent_run_ids_for_request("task") == []

    batch = agent_a.prepare_request_subagent_stop("task", reason="conversation_user_stop")
    assert batch.stops == ()
    assert store_a.load("bg-foreign-in-a-store").record["stop_requested"] is False
    assert store_b.load("bg-owner-b-own").record["stop_requested"] is False


def test_open_subagent_attempt_run_ids_discovers_pending_attempt_under_unknown_or_non_created_run(tmp_path: Path):
    repo = RuntimeRepository(tmp_path / "runtime.db")

    created_pending = repo.record_run_creation(
        owner_id="owner",
        goal="pending under unknown run",
        run_id="run-unknown-pending",
        attempt_status=ATTEMPT_STATUS_PENDING,
    )
    settled_run = repo.record_run_creation(
        owner_id="owner",
        goal="pending under non-created run",
        run_id="run-done-pending",
        attempt_status=ATTEMPT_STATUS_PENDING,
    )
    closed_run = repo.record_run_creation(
        owner_id="owner",
        goal="fully closed run",
        run_id="run-closed",
    )
    assert repo.settle_agent_run(
        agent_run_id=closed_run["agent_run_id"],
        attempt_id=closed_run["attempt_id"],
        status="done",
    )["settled"]

    # 将两个待发现 run 的 agent_runs.status 置为非 'created'（例如 'unknown' 与 'done'），
    # 同时保留对应 agent_attempts.status='pending'。
    with repo.transaction() as conn:
        conn.execute(
            "UPDATE agent_runs SET status = 'unknown' WHERE agent_run_id = ?",
            (created_pending["agent_run_id"],),
        )
        conn.execute(
            "UPDATE agent_runs SET status = 'done' WHERE agent_run_id = ?",
            (settled_run["agent_run_id"],),
        )

    open_ids, complete = repo.open_subagent_attempt_run_ids()
    assert complete is True
    assert open_ids == frozenset({"run-unknown-pending", "run-done-pending"})

    limited_ids, limited_complete = repo.open_subagent_attempt_run_ids(limit=1)
    assert limited_complete is False
    assert limited_ids == frozenset({"run-done-pending"})

    # 确认实际 SQL 查询计划继续走 idx_agent_attempts_status_ended 索引而不全表扫描。
    statements: list[str] = []
    orig_connect = repo._runtime_connect

    def traced_connect():
        conn = orig_connect()
        conn.set_trace_callback(statements.append)
        return conn

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(repo, "_runtime_connect", traced_connect)
        repo.open_subagent_attempt_run_ids()

    select_sql = next(sql for sql in statements if "agent_attempts" in sql and "UNION" in sql)
    with sqlite3.connect(repo.db_path) as conn:
        plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + select_sql)]
    assert any("idx_agent_attempts_status_ended" in detail for detail in plan), plan
