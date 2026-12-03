"""用真实 SQLite 写锁验证后台交接等待及超时保留。"""
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event

import pytest

from agent_py_agent.agent.conversation.background_restart_recovery import (
    BackgroundHandoffRecoveryError,
    recover_background_handoff,
)
from agent_py_agent.agent.gateway_parts.io import read_json_file
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.restart_service import (
    mark_restart_drained,
    restart_completed_path,
)
from agent_py_agent.agent.runtime_db.recovery_guard import RUNTIME_WRITE_BUSY_TIMEOUT_MS
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.cli.gateway_process import _cmd_gateway_run_setup
from agent_py_agent.tests.test_hotfix_r1_background_restart_recovery import _exited_predecessor


def test_handoff_recovers_exact_attempt_after_short_runtime_write_contention(tmp_path, monkeypatch):
    agent, marker, store, scheduler, repo, ref = _exited_predecessor(tmp_path)
    attempt_id = ref["runtime_authority"]["attempt_id"]
    run_id = ref["scheduler_claim"]["run_id"]
    entering_recovery = Event()
    recover_attempt = RuntimeRepository.recover_background_restart_attempt

    def observe_recovery(self, *args, **kwargs):
        entering_recovery.set()
        return recover_attempt(self, *args, **kwargs)

    monkeypatch.setattr(RuntimeRepository, "recover_background_restart_attempt", observe_recovery)

    with ThreadPoolExecutor(max_workers=1) as workers, closing(sqlite3.connect(repo.db_path)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        recovery = workers.submit(recover_background_handoff, agent, marker)
        assert entering_recovery.wait(5)
        time.sleep(0.1)
        assert not recovery.done()
        writer.rollback()
        assert recovery.result(timeout=5) == {
            "recovered": [{"claim_id": ref["claim_id"], "wake_id": ref["pending_wake"]}],
            "rejected": [],
        }

    assert repo.get_attempt(attempt_id)["status"] == "cancelled"
    assert scheduler.get_active_run(run_id)["status"] == "queued"
    assert store.claims.load(ref["thread_id"])["status"] == "cancelled"


def test_handoff_preserves_marker_and_claims_when_runtime_write_budget_expires(tmp_path):
    agent, marker, store, scheduler, repo, ref = _exited_predecessor(tmp_path / "runtime")
    paths = gateway_paths_from_root(tmp_path / "gateway")
    paths.root.mkdir()
    marker_path = restart_completed_path(paths)
    marker = mark_restart_drained(
        paths, {"request_id": marker["request_id"], "background_resume_refs": marker["background_resume_refs"]},
        old_pid=marker["old_pid"], old_process_started_at=0.0,
        active_turns_at_exit=0, cleanup_result=marker["cleanup_result"],
        old_process_identity=marker["old_process_identity"],
    )
    attempt_id = ref["runtime_authority"]["attempt_id"]
    run_id = ref["scheduler_claim"]["run_id"]

    with closing(sqlite3.connect(repo.db_path)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        started = time.monotonic()
        with pytest.raises(BackgroundHandoffRecoveryError) as error:
            _cmd_gateway_run_setup(agent, paths)
        assert time.monotonic() - started >= RUNTIME_WRITE_BUSY_TIMEOUT_MS / 1000 * 0.9
        assert error.value.__cause__.sqlite_errorcode == sqlite3.SQLITE_BUSY
        assert error.value.details["recovered_count"] == 0
        assert read_json_file(marker_path) == marker
        assert not paths.pid.exists()
        assert repo.get_attempt(attempt_id)["status"] == "running"
        assert scheduler.get_active_run(run_id)["status"] == "running"
        assert store.claims.load(ref["thread_id"])["status"] == "running"
        assert store.wakes.pending_one(ref["pending_wake"]) is not None

    assert recover_background_handoff(agent, read_json_file(marker_path))["rejected"] == []
    assert repo.get_attempt(attempt_id)["status"] == "cancelled"
    assert scheduler.get_active_run(run_id)["status"] == "queued"
