"""合成状态验证子代理原结果在磁盘恢复后提交；不改变磁盘容量，不启动工作进程。"""
import errno
import json
import sqlite3
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.orchestration.dispatch.capability_auto_sweep import (
    _reclaim_dead_running_runs,
)
from agent_py_agent.agent.agent_core.runner.session_pool import _raise_unsettled_worker_error
from agent_py_agent.agent.runtime_db import executor_liveness
from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.agent.subagents.manager_runner_result_payload import RecordRunnerResultParams
from agent_py_agent.agent.subagents.services.executor_recovery import recover_exited_runner
from agent_py_agent.agent.subagents.services.runner_result_service import (
    recover_unwritten_runner_results,
)
from agent_py_agent.tests.test_dispatch_liveness_and_revive import (
    _recover_closeouts,
    _wakes_for_attempt,
)
from agent_py_agent.tests.test_executor_exit_recovery import _running


def _database_error(code):
    error = sqlite3.DatabaseError("synthetic")
    error.sqlite_errorcode = code
    return error


def _original(task, attempt, ok):
    return RecordRunnerResultParams(
        run_id=task.id, attempt_id=attempt, dry_run=False, ok=ok, status="DONE" if ok else "FAILED",
        turn_end_reason="completed" if ok else "error", failure_type="" if ok else "runner_error",
        response="原有的结果正文，未重新执行。", message="原结论甲" if ok else "原失败乙",
    )


@pytest.mark.parametrize("ok", [True, False], ids=["completed", "failed"])
@pytest.mark.parametrize("at_closeout", [False, True], ids=["first_save", "terminal_save"])
def test_original_result_after_two_full_writes_wakes_once(tmp_path, monkeypatch, ok, at_closeout):
    manager, task, attempt, run = _running(tmp_path)
    original = _original(task, attempt, ok)
    supervisor = SubAgentManager(manager.workspace, owner_id="test/executor", owner_home_dir=str(tmp_path / "owner"))
    supervisor.conversation_store = manager.conversation_store
    writes = []
    refused = []

    def save_task(save, current):
        writes.append(current.id)
        if (not at_closeout or current.status == original.status) and len(refused) < 2:
            refused.append(current.id)
            raise OSError(errno.ENOSPC, "synthetic result write")
        return save(current)

    monkeypatch.setattr(manager, "save", partial(save_task, manager.save))
    monkeypatch.setattr(supervisor, "save", partial(save_task, supervisor.save))
    with executor_liveness.attempt_executor(manager.runtime_db, task.id, attempt):
        with pytest.raises((RuntimeError, OSError)) as first:
            manager.runner_result.record_runner_result(original)
    assert getattr(first.value, "error_code", "") == "SUBAGENT_RESULT_STORAGE_FULL"
    with pytest.raises(type(first.value)):
        _raise_unsettled_worker_error(first.value)
    count_before_duplicate = len(writes)
    with pytest.raises(type(first.value)):
        manager.runner_result.record_runner_result(_original(task, attempt, not ok))
    assert len(writes) == count_before_duplicate and refused == [task.id]
    agent = SimpleNamespace(subagents=supervisor)
    _reclaim_dead_running_runs(agent)
    assert refused == [task.id, task.id] and manager.load(task.id).status == "RUNNING"
    assert not _wakes_for_attempt(tmp_path, task.id, attempt)
    _reclaim_dead_running_runs(agent)
    _reclaim_dead_running_runs(agent)
    after = manager.load(task.id)
    assert after.status == original.status and after.runner_attempts == task.runner_attempts + 1
    with manager.runtime_db._runtime_connection() as db:
        assert [row[0] for row in db.execute("SELECT attempt_id FROM agent_attempts WHERE agent_run_id=?", (run,))] == [attempt]
    assert Path(after.runner_response_file).read_text(encoding="utf-8") == original.response
    assert json.loads(Path(after.runner_result_json).read_text(encoding="utf-8"))["message"] == original.message
    [(_path, wake)] = _wakes_for_attempt(tmp_path, task.id, attempt)
    assert wake["metadata"]["task_id"] == task.id
    assert wake["metadata"]["completion_message"] == original.response
    assert not executor_liveness.unwritten_attempts(manager.workspace)


def test_a_full_disk_after_the_final_state_was_saved_still_wakes_the_parent_once(tmp_path, monkeypatch):
    manager, task, attempt, _ = _running(tmp_path)
    original, save, final = _original(task, attempt, True), manager.save, []

    def save_task(current):
        final.append(current.status == original.status)
        if sum(final) == 2:  # 终态与收口事实已经落盘，之后的清账写不下。
            raise OSError(errno.ENOSPC, "synthetic closeout write")
        return save(current)

    monkeypatch.setattr(manager, "save", save_task)
    with executor_liveness.attempt_executor(manager.runtime_db, task.id, attempt):
        with pytest.raises(RuntimeError) as error:
            manager.runner_result.record_runner_result(original)
    assert error.value.error_code == "SUBAGENT_RESULT_STORAGE_FULL"
    for _ in range(3):
        _reclaim_dead_running_runs(SimpleNamespace(subagents=manager))
        _recover_closeouts(manager)
    after = manager.load(task.id)
    assert after.status == "DONE" and after.runner_attempts == task.runner_attempts + 1
    assert len(_wakes_for_attempt(tmp_path, task.id, attempt)) == 1
    assert not executor_liveness.unwritten_attempts(manager.workspace)


@pytest.mark.parametrize("error, kept", [
    (FileNotFoundError("synthetic"), False), (KeyError("synthetic"), False),
    (OSError(errno.EMFILE, "synthetic"), True), (OSError(errno.EIO, "synthetic"), True), (BlockingIOError("synthetic"), True),
    (_database_error(sqlite3.SQLITE_CANTOPEN), True), (_database_error(sqlite3.SQLITE_CORRUPT), False),
], ids=["folder_gone", "broken_record", "descriptors_used_up", "disk_error", "busy_lock", "database_not_open", "database_damaged"])
def test_a_result_that_cannot_be_written_does_not_stop_the_recovery_of_the_others(tmp_path, monkeypatch, caplog, error, kept):
    manager, task, attempt, _ = _running(tmp_path)
    executor_liveness.retain_attempt_result(manager.workspace, _original(task, attempt, True), 100.)
    with monkeypatch.context() as broken:
        broken.setattr(manager.runner_result, "_record_runner_result", lambda *_args: (_ for _ in ()).throw(error))
        assert recover_unwritten_runner_results(manager) == ({(task.id, attempt)} if kept else set())
    assert f"run={task.id} attempt={attempt}" in caplog.text
    assert bool(executor_liveness.unwritten_attempts(manager.workspace)) is kept
    assert recover_unwritten_runner_results(manager) == set()
    assert manager.load(task.id).status == ("DONE" if kept else "RUNNING")


def test_losing_process_memory_uses_existing_interrupted_result_once(tmp_path, monkeypatch):
    manager, task, attempt, _ = _running(tmp_path)
    with monkeypatch.context() as full:
        def refuse_write(current):
            raise OSError(errno.ENOSPC, "synthetic result write")
        full.setattr(manager, "save", refuse_write)
        with executor_liveness.attempt_executor(manager.runtime_db, task.id, attempt):
            with pytest.raises((RuntimeError, OSError)) as error:
                manager.runner_result.record_runner_result(_original(task, attempt, True))
        assert getattr(error.value, "error_code", "") == "SUBAGENT_RESULT_STORAGE_FULL"
    # 只换这份进程内登记，持久状态及实际进程不动。
    executor_liveness.retire_attempt_result(manager.workspace, executor_liveness.unwritten_attempts(manager.workspace)[task.id, attempt])
    observed = recover_exited_runner(manager, manager.load(task.id))
    assert observed["reason"] == "executor_returned_without_result" and observed["status"] == "FAILED"
    assert recover_exited_runner(manager, manager.load(task.id)) is None
    assert len(_wakes_for_attempt(tmp_path, task.id, attempt)) == 1
