"""启动没成功的子代理，重派时沿用原来的执行轮，原编号不能被当成"重复结果"作废。

12-25 锁库 30 秒那一项里真出过：两个子代理刚要启动，数据库被别的程序锁住，派工池交回 BLOCKED 结果；结果因"没有在途执行轮"被拒，
编号却进了放弃名单。5 秒后孤儿监督沿用同一预留重派，执行轮一激活就被自己的停止核对拦下，任务停在 RUNNING，直到网关重启。
另一种：数据库里已经激活、写任务文件时失败，账上"运行中"而任务待派，重派一直被拒；现在重派前先收掉这半轮。
"""
from __future__ import annotations

import sqlite3
from contextlib import nullcontext

import pytest

from agent_py_agent.agent.agent_core.orchestration.background import dispatch as background_dispatch
from agent_py_agent.agent.agent_core.orchestration.dispatch import capability_auto_sweep
from agent_py_agent.agent.agent_core.runner import worker as worker_module
from agent_py_agent.agent.agent_core.runner.gate import (
    ConcurrentRunnerParams,
    run_concurrent_runners,
)
from agent_py_agent.agent.concurrency.interrupt import register_interruptible
from agent_py_agent.agent.runtime_db.operations import RuntimeExecutionBusyError
from agent_py_agent.agent.subagents.manager_runner_result_payload import RecordRunnerResultParams
from agent_py_agent.agent.subagents.runner_control import runner_attempt_cancelled
from agent_py_agent.agent.subagents.runner_start import reserve_runner_start
from agent_py_agent.agent.subagents.services import runner_result_service
from agent_py_agent.agent.subagents.services.lifecycle_runner_attempts import prepare_runner_attempt
from agent_py_agent.tests.test_subagent_reserved_start_restart_pickup import (
    _current_attempt,
    _host,
    _manager,
    _reserved_jobs,
    _wait_dispatched,
)

FAILURES = [sqlite3.OperationalError("database is locked"), OSError(24, "Too many open files"),
            OSError(28, "No space left on device")]


@pytest.fixture(autouse=True)
def _in_process_dispatch(monkeypatch):
    monkeypatch.setattr(background_dispatch, "_use_inprocess_autostart", lambda _agent: True)


def _failed_start(monkeypatch, tmp_path, manager, failure):
    """两个子代理一起派：真实的派工池，建 worker 的那一刻出错。"""
    agent, _dispatched = _host(tmp_path, manager)
    tasks, attempts = _reserved_jobs(manager, 2)

    def broken(*_args, **_kwargs):
        raise failure

    monkeypatch.setattr(worker_module, "_build_worker_agent", broken)
    results = run_concurrent_runners(ConcurrentRunnerParams(
        agent=agent, pending_jobs=[(task.id, task, "") for task in tasks], runner_concurrency=2,
        runner_timeout_seconds=0.0, instruction="", start_runners=True, max_cards=0, probe=False,
        expected_attempt_ids=attempts))
    assert [result.ok for result, _after in results.values()] == [False, False]
    return tasks, attempts


@pytest.mark.parametrize("failure", FAILURES, ids=["locked", "descriptors", "disk"])
def test_a_start_that_failed_is_done_again_and_its_result_counts(tmp_path, monkeypatch, failure):
    manager = _manager(tmp_path, "managed")
    tasks, attempts = _failed_start(monkeypatch, tmp_path, manager, failure)
    for task in tasks:
        loaded = manager.load(task.id)
        assert (loaded.status, loaded.runner_abandoned_attempt_ids) == ("PLANNING", [])
        assert _current_attempt(manager, task.id) == (attempts[task.id], "pending")

    agent, dispatched = _host(tmp_path, manager, activate=True)
    assert capability_auto_sweep.supervise_stalled_orphans(agent)["orphans_revived"] == 2
    [batch] = _wait_dispatched(dispatched)
    assert batch["attempts"] == attempts, "沿用原来的预留"

    for task in tasks:
        assert not runner_attempt_cancelled(manager, task.id, attempts[task.id]), "重派出来的执行轮不能一上来就被拦下"
        result = manager.runner_result.record_runner_result(RecordRunnerResultParams(
            run_id=task.id, attempt_id=attempts[task.id], dry_run=False, ok=True, message="做完了", status="DONE"))
        assert result.ok
        assert manager.load(task.id).status != "RUNNING"


def _half_started(monkeypatch, tmp_path, manager, failure):
    """数据库已经记了"运行中"，紧接着写任务文件时出错。"""
    agent, _dispatched = _host(tmp_path, manager)
    [task], attempts = _reserved_jobs(manager, 1)
    real = manager.mutate

    def full(run_id, reducer, **options):
        if reducer.__name__ == "activate":
            raise failure
        return real(run_id, reducer, **options)

    monkeypatch.setattr(manager, "mutate", full)
    monkeypatch.setattr(worker_module, "_build_worker_agent", lambda *_args, **_kwargs: prepare_runner_attempt(
        manager, task.id, expected_attempt_id=attempts[task.id]))
    run_concurrent_runners(ConcurrentRunnerParams(
        agent=agent, pending_jobs=[(task.id, task, "")], runner_concurrency=1, runner_timeout_seconds=0.0,
        instruction="", start_runners=True, max_cards=0, probe=False, expected_attempt_ids=attempts))
    monkeypatch.setattr(manager, "mutate", real)
    assert manager.load(task.id).status == "PLANNING"
    assert _current_attempt(manager, task.id) == (attempts[task.id], "running")
    return task, attempts[task.id]


@pytest.mark.parametrize("failure", FAILURES, ids=["locked", "descriptors", "disk"])
def test_a_start_that_got_only_half_way_is_done_again_with_a_new_number(tmp_path, monkeypatch, failure):
    manager = _manager(tmp_path, "managed")
    task, half = _half_started(monkeypatch, tmp_path, manager, failure)

    agent, dispatched = _host(tmp_path, manager, activate=True)
    assert capability_auto_sweep.supervise_stalled_orphans(agent)["orphans_revived"] == 1
    [batch] = _wait_dispatched(dispatched)
    again = batch["attempts"][task.id]
    assert again != half
    assert _current_attempt(manager, task.id) == (again, "running")
    assert not runner_attempt_cancelled(manager, task.id, again)
    assert manager.runner_result.record_runner_result(RecordRunnerResultParams(
        run_id=task.id, attempt_id=again, dry_run=False, ok=True, message="做完了", status="DONE")).ok


@pytest.mark.parametrize("still", ["thread", "other-process"])
def test_an_attempt_somebody_still_works_on_is_left_alone(tmp_path, monkeypatch, still):
    manager = _manager(tmp_path, "managed")
    task, half = _half_started(monkeypatch, tmp_path, manager, FAILURES[0])
    if still == "thread":
        holder = register_interruptible(f"subagent-runner-attempt:{task.id}:{half}")
    else:
        monkeypatch.setattr(manager.runtime_db, "instance_id", "another-host-1")
        holder = nullcontext()
    with holder, pytest.raises(RuntimeExecutionBusyError):
        reserve_runner_start(manager, task.id)
    assert _current_attempt(manager, task.id) == (half, "running")


def test_a_repeated_result_of_a_finished_attempt_is_still_given_up(tmp_path):
    manager = _manager(tmp_path, "managed")
    [task], attempts = _reserved_jobs(manager, 1)
    prepare_runner_attempt(manager, task.id, expected_attempt_id=attempts[task.id])
    params = RecordRunnerResultParams(
        run_id=task.id, attempt_id=attempts[task.id], dry_run=False, ok=True, message="做完了", status="DONE")

    assert manager.runner_result.record_runner_result(params).ok
    assert not manager.runner_result.record_runner_result(params).ok
    assert manager.load(task.id).runner_abandoned_attempt_ids == [attempts[task.id]]


def test_nothing_is_given_up_while_the_database_cannot_be_asked(tmp_path, monkeypatch):
    manager = _manager(tmp_path, "managed")
    [task], attempts = _reserved_jobs(manager, 1)

    class Locked:
        def get_attempt(self, attempt_id):
            raise sqlite3.OperationalError("database is locked")

    params = RecordRunnerResultParams(
        run_id=task.id, attempt_id=attempts[task.id], dry_run=False, ok=False, message="没启动成", status="BLOCKED")
    loaded = manager.load(task.id)
    real = manager.runtime_db
    monkeypatch.setattr(manager, "runtime_db", Locked())
    runner_result_service._abandon_inactive_duplicate_attempt(manager, loaded, params)
    monkeypatch.setattr(manager, "runtime_db", real)

    assert manager.load(task.id).runner_abandoned_attempt_ids == []
