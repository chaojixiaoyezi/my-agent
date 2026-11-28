"""后台失败的领取和执行事务使用同一来源事实；历史未标记与停止调用保持关闭。"""
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.agent_core.runtime_mixin import _bind_main_agent_authority
from agent_py_agent.agent.conversation import background_claim, runtime, wake_poison
from agent_py_agent.agent.conversation.claim_execution_binding import current_claim_execution
from agent_py_agent.agent.runtime_db.operations import (
    BackgroundFailedRootAuthorityRequired,
    RuntimeConflictError,
    RuntimeRecoveryRequiredError,
    RuntimeStopFenced,
)
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.tests.test_im_execution_threads import fixture_agent
from agent_py_agent.tests.test_plan_w2_recovery_budget import _scheduler


def _case(tmp_path, origin):
    agent, thread = fixture_agent(tmp_path, channel="tui", identity=OwnerIdentity.local_main())
    repo = RuntimeRepository(agent.root / "runtime.db")
    agent.subagents = SimpleNamespace(runtime_db=repo)
    agent.config.gateway_workspace = str(tmp_path / "gateway")
    scheduler, _ = _scheduler(agent)
    task_id = "slice-task"
    scheduler.store.tasks.bind({"thread_id": thread.thread_id, "task_id": task_id, "goal": "核验后台恢复"})
    params = RunParams(source="background_main_agent", request_id="slice", run_id="original",
                       task_id=task_id, task_attributes={"conversation_thread_id": thread.thread_id})
    started = _bind_main_agent_authority(agent, replace(params, source=origin))
    row = repo.agent_run_for_run_id(params.run_id)
    assert repo.settle_agent_run(agent_run_id=row["agent_run_id"], attempt_id=started.attempt_id, status="failed")["settled"]
    return agent, repo, scheduler, params, started.attempt_id, row["agent_run_id"]


def _run(scheduler, params, reason, run):
    settlements = []
    attempt = SimpleNamespace(begin=lambda _: "", settled=lambda status, admission: settlements.append((status, admission)))
    dependencies = replace(runtime._background_claim_dependencies(scheduler), run_once=run, attempt=attempt)
    result = background_claim.run_claimed(dependencies, {
        "thread_id": params.task_attributes["conversation_thread_id"], "task_id": params.task_id,
        "reason": reason, "now": 1000.0,
    })
    return result, settlements


@pytest.mark.parametrize("reason", ["progress_policy", "session_message", "user_input_yield_continue",
                                     runtime.SESSION_TASK_WAKE_REASON, "scheduled_job_due"])
def test_background_failure_allows_next_claim_and_generation(tmp_path, reason):
    agent, repo, scheduler, params, first, agent_run_id = _case(tmp_path, "background_main_agent")
    assert json.loads(repo.get_attempt(first)["metadata_json"])["invocation_source"] == params.source
    result, settlements = _run(scheduler, params, reason, lambda _: _bind_main_agent_authority(agent, params))
    assert result and result.attempt_id != first
    assert settlements == [(wake_poison.WAKE_CLAIM_FINISHED, "")]
    current = repo.get_attempt(result.attempt_id)
    meta = json.loads(current["metadata_json"])
    assert current["attempt_generation"] == 2 and current["agent_run_id"] == agent_run_id
    assert repo.failed_attempt_background_resumable(result.attempt_id) and not repo.failed_attempt_background_resumable("missing")
    assert meta["invocation_source"] == params.source and meta["runner_pid"] > 0 and meta["runner_start_time"]


@pytest.mark.parametrize("origin", ["gateway", "", "future_source", "scheduler_tool", "background_user_action_notice"])
def test_only_recorded_background_origin_supplies_implicit_permission(tmp_path, origin):
    agent, repo, scheduler, params, first, agent_run_id = _case(tmp_path, origin)
    auto = origin in {"scheduler_tool", "background_user_action_notice"}
    assert repo.failed_attempt_background_resumable(first) is auto
    calls = []

    def run(_):
        calls.append(_bind_main_agent_authority(agent, params))
        return calls[-1]

    result, settled = _run(scheduler, params, "progress_policy", run)
    assert bool(result) is auto and bool(calls) is auto
    if not auto:
        assert settled == [(wake_poison.WAKE_CLAIM_NOT_EXECUTED, "authority_state_unconfirmed")]
        assert repo.get_agent_run(agent_run_id)["current_attempt_id"] == first


@pytest.mark.parametrize("origin", ["background_main_agent", "gateway", ""])
def test_pending_activation_keeps_the_original_origin(tmp_path, origin):
    repo = RuntimeRepository(tmp_path / "runtime.db")
    created = repo.record_run_creation(owner_id="local/main", run_id="reserved", role="main",
                                       attempt_status="pending", invocation_source=origin)
    current = repo.create_attempt(created["agent_run_id"], reuse_pending=True,
                                  expected_pending_attempt_id=created["attempt_id"], invocation_source="scheduler_tool")
    metadata = json.loads(current["metadata_json"])
    assert current["attempt_id"] == created["attempt_id"] and current["attempt_generation"] == 1
    assert metadata.get("invocation_source", "") == origin and metadata["runner_pid"] > 0
    assert repo.failed_attempt_background_resumable(current["attempt_id"]) is (origin == "background_main_agent")


@pytest.mark.parametrize("race", [False, True])
def test_stop_before_admission_or_before_bind_never_executes(tmp_path, race):
    agent, repo, scheduler, params, first, agent_run_id = _case(tmp_path, "background_main_agent")
    target = [(params.task_attributes["conversation_thread_id"], agent_run_id, first)]
    if not race:
        assert repo.publish_thread_stop(target, "owner-stop")
    calls = []

    def admitted(_):
        assert race and repo.publish_thread_stop(target, "owner-stop")
        calls.append(_bind_main_agent_authority(agent, params))
        return calls[-1]

    result, settled = _run(scheduler, params, "progress_policy", admitted)
    assert not calls and result is None and not repo.failed_attempt_background_resumable(first)
    assert repo.get_agent_run(agent_run_id)["current_attempt_id"] == first
    assert settled == [(wake_poison.WAKE_CLAIM_NOT_EXECUTED,
                        "authority_recovery_required" if race else "authority_state_unconfirmed")]
    if race:
        assert wake_poison.verdict_for_admission(settled[0][1]).kind == wake_poison.WAKE_VERDICT_NEUTRAL


def test_stop_after_goal_grant_refuses_background_and_allows_new_foreground(tmp_path, monkeypatch):
    agent, repo, scheduler, params, first, agent_run_id = _case(tmp_path, "gateway")
    thread_id = params.task_attributes["conversation_thread_id"]
    agent.conversation_store.goals.create({"thread_id": thread_id, "task_id": params.task_id, "objective": "继续核对"})
    granted, stopped = Event(), Event()
    original = repo.create_attempt

    def publish():
        assert granted.wait(10)
        assert repo.publish_thread_stop([(thread_id, agent_run_id, first)], "owner-stop")
        stopped.set()

    def create(run_id, **kwargs):
        assert kwargs.get("authorized_failed_attempt_id") == first
        granted.set()
        assert stopped.wait(10)
        return original(run_id, **kwargs)

    def run(_):
        _bind_main_agent_authority(agent, params)
        pytest.fail("已停旧代签发了新的后台执行权")

    with ThreadPoolExecutor(max_workers=1) as pool, monkeypatch.context() as patch:
        worker = pool.submit(publish)
        patch.setattr(repo, "create_attempt", create)
        result, settled = _run(scheduler, params, "progress_policy", run)
        worker.result(timeout=10)
    assert result is None and settled == [(wake_poison.WAKE_CLAIM_NOT_EXECUTED, "authority_recovery_required")]
    assert repo.get_agent_run(agent_run_id)["current_attempt_id"] == first
    assert len(repo.attempts_for_run(agent_run_id)) == 1 and repo.get_agent_run_exec_lock(agent_run_id) is None
    with pytest.raises(BackgroundFailedRootAuthorityRequired) as refused:
        repo.create_attempt(agent_run_id, invocation_source=params.source)
    assert isinstance(refused.value.__cause__, RuntimeStopFenced) and str(refused.value) == str(refused.value.__cause__)
    resumed = _bind_main_agent_authority(agent, replace(params, source="gateway", request_id="new-user-turn"))
    assert repo.get_attempt(resumed.attempt_id)["attempt_generation"] == 2


@pytest.mark.parametrize("source", ["scheduler_tool", "background_user_action_notice"])
@pytest.mark.parametrize("stopped", [False, True])
def test_host_background_entry_needs_no_goal_and_respects_stop(tmp_path, source, stopped):
    agent, repo, _, params, first, run_id = _case(tmp_path, "gateway")
    if stopped:
        assert repo.publish_thread_stop([(params.task_attributes["conversation_thread_id"], run_id, first)], "stop")
        with pytest.raises(BackgroundFailedRootAuthorityRequired):
            _bind_main_agent_authority(agent, replace(params, source=source))
        assert len(repo.attempts_for_run(run_id)) == 1 and repo.get_agent_run_exec_lock(run_id) is None
    else:
        bound = _bind_main_agent_authority(agent, replace(params, source=source))
        assert repo.get_attempt(bound.attempt_id)["attempt_generation"] == 2


def test_claim_clock_matches_explicit_tick_and_transient_conflict_stays_distinct(tmp_path, monkeypatch):
    _, _, scheduler, params, _, _ = _case(tmp_path, "background_main_agent")

    heartbeats = []
    original_start = background_claim._start_heartbeat

    def start(*args, **kwargs):
        heartbeat = original_start(*args, **kwargs)
        heartbeats.append(heartbeat)
        return heartbeat

    monkeypatch.setattr(background_claim, "_start_heartbeat", start)

    def observe(_):
        heartbeats[0].run()
        claim = current_claim_execution()
        row, error = claim.claims.load_report(claim.thread_id, claim_scope_id=claim.claim_scope_id)
        now = claim.clock()
        assert not error and 1000 < row["heartbeat_at"] <= now < row["expires_at"] <= now + scheduler.claim_ttl_seconds
        return True

    assert _run(scheduler, params, "progress_policy", observe)[0]
    assert wake_poison.verdict_for_error(RuntimeConflictError("busy")).kind == wake_poison.WAKE_VERDICT_NEUTRAL
    assert wake_poison.verdict_for_error(RuntimeRecoveryRequiredError("pending")).kind == wake_poison.WAKE_VERDICT_NEUTRAL
    assert not wake_poison._is_transient(BackgroundFailedRootAuthorityRequired("missing grant"))
