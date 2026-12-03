"""验证缺权威行时只能为原 owner 清理，并保留严格退出证明。"""

import logging
import os
import sqlite3
from collections import OrderedDict
from contextlib import closing
from dataclasses import replace

import pytest

from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.runtime_db.operations import RuntimeConflictError
from agent_py_agent.agent.runtime_db.run_cancellation import (
    RuntimeCancellationConflict,
    RuntimeCancellationTarget,
)
from agent_py_agent.agent.runtime_errors import runtime_error_report
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.subagents import cancellation, cancellation_hosts
from agent_py_agent.agent.subagents.authorization_gate import (
    AuthorizationError,
    OperationRequest,
    SubagentAuthorityMissing,
    authorize_operation,
)


@pytest.fixture
def agent(tmp_path, monkeypatch):
    monkeypatch.setattr(cancellation, "_stop_failure_signatures", OrderedDict())
    return SimpleAgent(AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home")), tmp_path)


def _child(agent):
    return agent.subagents.create_run(goal="原任务", parent_id="root", root_id="root", depth=1, role="worker")


def _remove_authority(manager, child):
    repo = manager.runtime_db
    # 刻意构造文件层尚存而 AgentRun 权威行遗失的旧数据。
    with closing(sqlite3.connect(repo.db_path)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        row = repo.agent_run_for_run_id(child.id)
        assert row is not None
        conn.execute("DELETE FROM agent_runs WHERE agent_run_id = ?", (row["agent_run_id"],))
    assert repo.agent_run_for_run_id(child.id) is None


@pytest.mark.parametrize(("host", "code"), [
    ("exited", None),
    ("replaced", None),
    ("alive", "RUNNER_WORKER_STILL_ALIVE"),
    ("unknown", "RUNNER_WORKER_EXIT_UNCONFIRMED"),
    ("probe-error", "RUNNER_WORKER_EXIT_UNCONFIRMED"),
    ("missing-session", "RUNNER_WORKER_EXIT_UNCONFIRMED"),
])
def test_conversation_cancel_preserves_physical_proof_and_stops_sibling(agent, monkeypatch, host, code):
    manager = agent.subagents
    child, sibling = _child(agent), _child(agent)
    pid = os.getpid()
    attempt = manager.lifecycle.prepare_runner_attempt(child.id).runner_active_attempt_id
    manager.lifecycle.prepare_runner_attempt(sibling.id)

    def publish(task):
        task.attributes["background_start"] = {"pid": pid, "launch_id": "launch", "attempt_id": attempt}
        if host != "missing-session":
            task.attributes["runner_session"] = {
                "run_id": task.id, "attempt_id": attempt, "session_id": "session",
                "launch_id": "launch", "in_process": False, "worker_pid": pid,
                "worker_birth_token": "original",
                "status": "completed" if host in {"exited", "replaced"} else "running",
                "started_at": 1.0, "heartbeat_at": 1.0, "ended_at": 1.0 if host in {"exited", "replaced"} else 0.0,
            }

    manager.mutate(child.id, publish)
    _remove_authority(manager, child)
    monkeypatch.setattr(cancellation_hosts, "is_pid_alive", lambda _: host not in {"exited", "probe-error"})
    monkeypatch.setattr(cancellation_hosts, "_process_instance_terminated", lambda *_: host == "exited")
    monkeypatch.setattr(
        cancellation_hosts, "capture_process_birth_token", lambda _: "" if host == "unknown" else "observed",
    )
    monkeypatch.setattr(cancellation_hosts, "_birth_token_matches", lambda *_: host != "replaced")
    monkeypatch.setattr(
        cancellation, "escalate_exclusive_runner_stop",
        lambda _: pytest.fail("缺权威时不能升级为强杀活宿主"),
    )

    batch = agent.prepare_request_subagent_stop("root", reason="conversation_user_stop")
    result = cancellation.cleanup_subagent_stops(batch)
    by_id = {row["run_id"]: row for row in result["cancelled"]}

    assert by_id[sibling.id]["runtime_authority"]["status"] == "cancelled"
    assert by_id[child.id]["runtime_authority"]["status"] == "authority_absent"
    assert manager.runtime_db.agent_run_for_run_id(child.id) is None
    assert manager.load(child.id).status == manager.load(sibling.id).status == "CANCELLED"
    assert result["ok"] is (code is None), result
    assert [row["error_code"] for row in result["failed"]] == ([code] if code else [])
    if code is None:
        assert by_id[child.id]["pid_report"]["status"] == ("exited" if host == "exited" else "instance_replaced")
        assert "orphan_stop_pending" not in manager.load(child.id).attributes
        assert not agent.prepare_request_subagent_stop("root", reason="conversation_user_stop").stops
    else:
        assert "orphan_stop_pending" in manager.load(child.id).attributes
        if host == "alive":
            # 原宿主晚到的收尾回执与下一次真实索引选择必须能收口。
            def mark_exited(task):
                task.attributes["runner_session"].update(status="completed", ended_at=2.0)
            manager.mutate(child.id, mark_exited)
            monkeypatch.setattr(cancellation_hosts, "is_pid_alive", lambda _: False)
            monkeypatch.setattr(cancellation_hosts, "_process_instance_terminated", lambda *_: True)
            expected = []
        else:
            expected = [code]
        retry = cancellation.cleanup_subagent_stops(
            agent.prepare_request_subagent_stop("root", reason="conversation_user_stop"),
        )
        assert [row["run_id"] for row in retry["cancelled"]] == [child.id]
        assert [row["error_code"] for row in retry["failed"]] == expected
        if host == "alive":
            assert retry["ok"] and "orphan_stop_pending" not in manager.load(child.id).attributes
            assert not agent.prepare_request_subagent_stop("root", reason="conversation_user_stop").stops


def test_gate_checks_owner_before_typed_authority_absence(agent, monkeypatch):
    manager = agent.subagents
    task = _child(agent)
    _remove_authority(manager, task)
    request = OperationRequest("dispatch", task.id, requester_owner=agent.home_paths.owner_id)
    with pytest.raises(SubagentAuthorityMissing) as missing:
        authorize_operation(manager, request)
    assert missing.value.run_id == task.id
    assert runtime_error_report(missing.value)["category"] == "authorization"

    monkeypatch.setattr(agent, "home_paths", replace(agent.home_paths, owner_id="other/owner"))
    monkeypatch.setattr(agent, "subagent_run_ids_for_request", lambda _: [task.id])
    with pytest.raises(AuthorizationError) as denied:
        agent.prepare_request_subagent_stop("root", reason="conversation_user_stop")
    assert type(denied.value) is AuthorizationError
    assert manager.load(task.id).status != "CANCELLED"


def test_cancellation_failure_signature_logging_is_correlated(caplog):
    row = {"run_id": "run-hotfix-w1-logging", "error_code": "RUNNER_WORKER_STILL_ALIVE"}
    batch = cancellation.FrozenSubagentStops(failed=(row, row))
    with caplog.at_level(logging.WARNING, logger=cancellation.__name__):
        cancellation.cleanup_subagent_stops(batch)
        cancellation.cleanup_subagent_stops(batch)
        assert len(caplog.records) == 1
        with cancellation.subagent_stop_retry_logging(attempts=2, next_retry_s=120):
            cancellation.cleanup_subagent_stops(batch)
            cancellation.cleanup_subagent_stops(batch)
    assert len(caplog.records) == 2
    assert "run_id=run-hotfix-w1-logging reason_code=RUNNER_WORKER_STILL_ALIVE" in caplog.messages[1]
    assert "attempts=2 next_retry_s=120.000" in caplog.messages[1]


def test_selection_failure_without_child_id_preserves_original_receipt():
    failure = {"context": "task_stop.children", "error_code": "PERMISSION_DENIED"}
    result = cancellation.cleanup_subagent_stops(cancellation.FrozenSubagentStops(failed=(failure,)))
    assert not result["ok"] and result["failed"] == [failure]


@pytest.mark.parametrize("error", [
    RuntimeConflictError("原执行轮已变化"),
    RuntimeCancellationConflict(RuntimeCancellationTarget("task", "run", "agent", "attempt"), "stale_attempt"),
])
def test_stop_conflicts_report_structured_category(error):
    report = runtime_error_report(error, context="subagent_stop.authority")
    assert report["category"] == "state_conflict"
    assert report["error_code"] == "RUNTIME_CONFLICT"
