"""Wave P #5：在隔离的双 owner 写链上验证后台派工启动切片和预留身份。"""
from __future__ import annotations

import pytest

from agent_py_agent.agent.agent_core.orchestration.background import dispatch as background
from agent_py_agent.agent.agent_core.runner import dispatch as runner
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.subagents.manager_runner_result_payload import RecordRunnerResultParams
from agent_py_agent.agent.subagents.process_control import (
    BackgroundStartUpdate,
    reclaim_background_start,
)
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.cli._dispatch import _dispatch_params
from agent_py_agent.cli.dispatch_background import BackgroundLaunchUpdate, mark_background_launch
from agent_py_agent.cli.models import SubagentsDispatchOptions


@pytest.fixture(params=[OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "ou_wave_p")],
                ids=["local-main", "feishu-scoped"])
def dispatch_agent(tmp_path, request):
    owner = request.param
    home = tmp_path / "home"
    config = AgentConfig(
        model_backend="echo", my_agent_home=str(home), enable_plugins=False,
        my_agent_owner_provider=owner.provider, my_agent_owner_kind=owner.owner_kind,
        my_agent_owner_id=owner.owner_id, runner_start_rate="1", runner_concurrency="1",
        runner_role_limits={"checker": 0, "worker": 2},
    )
    agent = SimpleAgent(config, resolve_owner_home(home, owner).home_dir)
    try:
        yield agent
    finally:
        agent.tools.close_mcp_clients()


def _capture_dispatch(monkeypatch, agent):
    captured = {}
    dispatch = agent.dispatch_subagents

    def capture(*args, **kwargs):
        report = dispatch(*args, **kwargs)
        captured["report"] = report
        return report

    def handoff(host, request, _mark_errors):
        captured["request"] = request
        background._remember_background_dispatch(host, request.launch_id, request.run_ids, "test-dispatch")
        background._background_dispatch_worker(request)
        return {"status": "started", "launch_id": request.launch_id}

    monkeypatch.setattr(agent, "dispatch_subagents", capture)
    monkeypatch.setattr(background, "_start_inprocess_dispatch", handoff)
    return captured


def _background_start(manager, run_id):
    return manager.load(run_id).attributes["background_start"]


def _complete_runner(manager, params):
    manager.lifecycle.prepare_runner_attempt(params.run_id, expected_attempt_id=params.expected_attempt_id)
    return manager.runner_result.record_runner_result(RecordRunnerResultParams(
        run_id=params.run_id, dry_run=False, ok=True, message="执行完成",
        attempt_id=params.expected_attempt_id, status="DONE", turn_end_reason="completed",
    ))


@pytest.mark.parametrize("include_remainder", [False, True], ids=["first-slice", "continuation"])
def test_disabled_role_does_not_consume_start_slice(dispatch_agent, monkeypatch, include_remainder):
    manager = dispatch_agent.subagents
    disabled = manager.create_run(goal="禁用角色", role="checker")
    runnable = manager.create_run(goal="首切片启动", role="worker")
    tasks = [disabled, runnable]
    if include_remainder:
        tasks.append(manager.create_run(goal="下一切片启动", role="worker"))
    captured = _capture_dispatch(monkeypatch, dispatch_agent)
    started = []

    def run_worker(params):
        request = captured["request"]
        assert params.expected_attempt_id == request.params.expected_attempt_ids[params.run_id]
        if include_remainder:
            remainder = tasks[-1].id
            record = _background_start(manager, remainder)
            assert record["status"] == "running"
            assert record["attempt_id"] == request.params.expected_attempt_ids[remainder]
        started.append(params.run_id)
        return _complete_runner(manager, params)

    monkeypatch.setattr(runner, "_run_subagent_worker", run_worker)
    accepted = background.auto_start_tasks(dispatch_agent, tasks, {})
    assert accepted["status"] == "started"
    assert started == [task.id for task in tasks[1:]]
    records = captured["report"].records
    assert [(record.run_id, record.applied) for record in records if record.action == "runner_role_blocked"] == [
        (disabled.id, False),
    ]
    assert [record.run_id for record in records if record.action == "runner_slice_deferred"] == (
        [tasks[-1].id] if include_remainder else []
    )
    assert [record.run_id for record in records if record.step == "runner" and record.applied] == started
    assert _background_start(manager, disabled.id)["status"] == "reclaimed"
    assert manager.runtime_db.get_attempt(captured["request"].params.expected_attempt_ids[disabled.id])["status"] == "pending"
    assert all(manager.load(run_id).status == "DONE" for run_id in started)


def test_next_slice_does_not_start_a_superseded_launch(dispatch_agent, monkeypatch):
    manager = dispatch_agent.subagents
    first = manager.create_run(goal="先执行的成员", role="worker")
    remainder = manager.create_run(goal="续片时已被接管", role="worker")
    captured = _capture_dispatch(monkeypatch, dispatch_agent)
    started = []

    def run_worker(params):
        started.append(params.run_id)
        result = _complete_runner(manager, params)
        original = captured["request"].params.expected_attempt_ids[remainder.id]
        manager.mutate(remainder.id, reclaim_background_start)
        manager.lifecycle.update_background_start(remainder.id, BackgroundStartUpdate(
            "newer-launch", "launching", replace_launch=True, attempt_id=original,
        ))
        return result

    monkeypatch.setattr(runner, "_run_subagent_worker", run_worker)
    accepted = background.auto_start_tasks(dispatch_agent, [first, remainder], {})
    assert accepted["status"] == "started"
    assert started == [first.id]
    record = _background_start(manager, remainder.id)
    assert (record["launch_id"], record["status"]) == ("newer-launch", "launching")
    assert record["attempt_id"] == captured["request"].params.expected_attempt_ids[remainder.id]
    assert [record.action for record in captured["report"].records if record.run_id == remainder.id
            and record.step == "runner_selection"] == ["runner_slice_deferred", "runner_reservation_invalid"]


def test_child_process_handoff_excludes_policy_blocked_members(dispatch_agent, monkeypatch):
    manager = dispatch_agent.subagents
    tasks = [manager.create_run(goal="禁用角色", role="checker")]
    tasks.extend(manager.create_run(goal=f"角色预算中的第 {index} 项", role="worker") for index in range(3))
    blocked = [tasks[0].id, tasks[-1].id]
    eligible = [task.id for task in tasks[1:3]]
    captured = {}

    def start_process(_agent, request, mark_errors):
        assert not mark_errors
        captured["request"] = request
        assert background.mark_background_start(request, status="running", pid=12345) == []
        # 子进程原 CLI 的收尾只能写 argv 内的成员。
        assert background.mark_background_start(request, status="finished", pid=12345) == []
        return {"status": "started", "run_ids": request.run_ids}

    monkeypatch.setattr(background, "_use_inprocess_autostart", lambda _agent: False)
    monkeypatch.setattr(background, "_start_background_process", start_process)
    result = background.auto_start_tasks(dispatch_agent, tasks, {})
    assert result["status"] == "started"
    assert result["run_ids"] == eligible
    assert result["role_blocked_run_ids"] == blocked
    assert set(captured["request"].params.expected_attempt_ids) == set(eligible)
    for run_id in blocked:
        record = _background_start(manager, run_id)
        assert record["status"] == "reclaimed"
        assert manager.runtime_db.get_attempt(record["attempt_id"])["status"] == "pending"
    for run_id, attempt_id in captured["request"].params.expected_attempt_ids.items():
        assert _background_start(manager, run_id)["attempt_id"] == attempt_id


def test_detached_role_change_preserves_blocked_receipt_through_cli_closeout(dispatch_agent, monkeypatch):
    manager = dispatch_agent.subagents
    disabled = manager.create_run(goal="交接后被角色策略阻止", role="checker")
    eligible = manager.create_run(goal="同批次仍可运行", role="worker")
    dispatch_agent.config.runner_role_limits = {"checker": 1, "worker": 1}
    started = []

    def run_worker(params):
        started.append(params.run_id)
        return _complete_runner(manager, params)

    def start_process(agent, request, mark_errors):
        assert not mark_errors
        assert request.run_ids == [disabled.id, eligible.id]
        options = SubagentsDispatchOptions(
            mutate_state=True, start_runners=True, planner=False, max_runners=2, limit=20, reviewer="wave-p",
            note="", instruction="", max_cards=0, probe=False, take_over_by="", locked_files=[], interval=30,
            max_cycles=0, advance=False, force_lock=False, watch=False, run_ids=request.run_ids,
            background_launch_id=request.launch_id, expected_attempt_ids=request.params.expected_attempt_ids,
        )
        assert mark_background_launch(agent, options, BackgroundLaunchUpdate("running")).ok
        agent.config.runner_role_limits = {"checker": 0, "worker": 1}
        report = agent.dispatch_subagents(request.router, request.cfg, params=_dispatch_params(options))
        assert any(record.action == "runner_role_blocked" and record.run_id == disabled.id for record in report.records)
        finished = mark_background_launch(agent, options, BackgroundLaunchUpdate("finished"))
        assert disabled.id in {error["run_id"] for error in finished.save_errors}
        return {"status": "started", "run_ids": request.run_ids}

    monkeypatch.setattr(background, "_use_inprocess_autostart", lambda _agent: False)
    monkeypatch.setattr(background, "_start_background_process", start_process)
    monkeypatch.setattr(runner, "_run_subagent_worker", run_worker)
    launch = background.auto_start_tasks(dispatch_agent, [disabled, eligible], {})
    assert launch["status"] == "started"
    assert started == [eligible.id]
    blocked = _background_start(manager, disabled.id)
    assert blocked["status"] == "reclaimed"
    assert blocked["error"].startswith("runner_role_blocked:")
    assert manager.runtime_db.get_attempt(blocked["attempt_id"])["status"] == "pending"
    assert manager.load(eligible.id).status == "DONE"

    dispatch_agent.config.runner_role_limits = {"checker": 1, "worker": 1}
    monkeypatch.setattr(background, "_use_inprocess_autostart", lambda _agent: True)
    _capture_dispatch(monkeypatch, dispatch_agent)
    next_launch = background.auto_start_tasks(
        dispatch_agent, [manager.load(disabled.id)], {},
        expected_attempt_ids={disabled.id: blocked["attempt_id"]},
    )
    assert next_launch["status"] == "started"
    assert next_launch["launch_id"] != blocked["launch_id"]
    assert _background_start(manager, disabled.id)["attempt_id"] == blocked["attempt_id"]
    assert started == [eligible.id, disabled.id]
    assert manager.load(disabled.id).status == "DONE"


def test_failed_role_receipt_does_not_hide_or_stop_eligible_sibling(dispatch_agent, monkeypatch):
    manager = dispatch_agent.subagents
    disabled = manager.create_run(goal="阻止回执暂不可写", role="checker")
    eligible = manager.create_run(goal="同批次仍可运行", role="worker")
    _capture_dispatch(monkeypatch, dispatch_agent)
    update_background_start = manager.lifecycle.update_background_start

    def fail_blocked(run_id, update, **options):
        if run_id == disabled.id and update.status == "reclaimed":
            raise OSError(5, "cannot write blocked launch receipt")
        return update_background_start(run_id, update, **options)

    monkeypatch.setattr(manager.lifecycle, "update_background_start", fail_blocked)
    monkeypatch.setattr(runner, "_run_subagent_worker", lambda params: _complete_runner(manager, params))
    launch = background.auto_start_tasks(dispatch_agent, [disabled, eligible], {})
    completion = dispatch_agent._background_subagent_dispatches[launch["launch_id"]]
    assert completion["status"] == "failed"
    assert completion["started_run_ids"] == [eligible.id]
    assert completion["role_blocked_run_ids"] == [disabled.id]
    assert [item["error_code"] for item in completion["background_mark_errors"]] == [
        "runner_role_block_receipt_unconfirmed",
    ]
    assert manager.load(eligible.id).status == "DONE"


def test_started_member_write_failure_is_retained_in_batch_receipt(dispatch_agent, monkeypatch):
    manager = dispatch_agent.subagents
    task = manager.create_run(goal="运行完成但启动回执未写入", role="worker")
    _capture_dispatch(monkeypatch, dispatch_agent)
    update_background_start = manager.lifecycle.update_background_start

    def fail_finished(run_id, update, **options):
        if update.status == "finished":
            raise OSError(5, "cannot write launch receipt")
        return update_background_start(run_id, update, **options)

    monkeypatch.setattr(manager.lifecycle, "update_background_start", fail_finished)
    monkeypatch.setattr(runner, "_run_subagent_worker", lambda params: _complete_runner(manager, params))
    launch = background.auto_start_tasks(dispatch_agent, [task], {})
    assert launch["status"] == "started"
    completion = dispatch_agent._background_subagent_dispatches[launch["launch_id"]]
    assert completion["status"] == "failed"
    assert completion["started_run_ids"] == [task.id]
    assert [item["run_id"] for item in completion["background_mark_errors"]] == [task.id]
    assert manager.load(task.id).status == "DONE"
    assert _background_start(manager, task.id)["status"] == "running"
