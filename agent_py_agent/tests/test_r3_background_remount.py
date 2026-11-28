"""失败前台根的后台再挂载只接受同任务授权，并绑定已确认的失败代次。"""

import json
from dataclasses import asdict, replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.agent_core.runtime_mixin import _bind_main_agent_authority
from agent_py_agent.agent.conversation import background_claim, runtime
from agent_py_agent.agent.conversation.claim_execution_binding import (
    ClaimExecutionBinding,
    bind_claim_execution,
    publish_claim_runtime_authority,
)
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.request_owner_binding import REQUEST_OWNER_KEY
from agent_py_agent.agent.runtime_db.operations import (
    RuntimeRecoveryRequiredError,
    RuntimeStopFenced,
)
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.tests.test_im_execution_threads import fixture_agent
from agent_py_agent.tests.test_plan_w2_recovery_budget import _scheduler


def _failed_root(tmp_path, *, detached=False, closeout_payload=None):
    agent, thread = fixture_agent(tmp_path, channel="tui", identity=OwnerIdentity.local_main())
    agent.config = AgentConfig(gateway_workspace=str(tmp_path / "gateway"))
    repo = RuntimeRepository(str(agent.root / "runtime.db"))
    agent.subagents = SimpleNamespace(runtime_db=repo)
    params = RunParams(
        source="background_main_agent",
        request_id="wake",
        task_id="task",
        run_id="worker",
        task_attributes={"conversation_thread_id": thread.thread_id},
    )
    agent.conversation_store.tasks.bind(
        {
            "thread_id": thread.thread_id,
            "task_id": params.task_id,
            "goal": "核对结果",
            "cancellation_scope": "detached" if detached else "foreground",
        }
    )
    record = repo.record_run_creation(
        owner_id=agent.home_paths.owner_id,
        thread_id=thread.thread_id,
        conversation_task_id=params.task_id,
        run_id="original-turn",
        role="main",
    )
    outcome = repo.settle_agent_run(
        agent_run_id=record["agent_run_id"],
        attempt_id=record["attempt_id"],
        status="failed",
        payload=closeout_payload,
    )
    assert outcome["settled"]
    return agent, repo, record, params


@pytest.mark.parametrize("grant", ["missing", "other_task", "goal", "detached"])
def test_background_root_requires_exact_grant(tmp_path, grant):
    agent, repo, record, params = _failed_root(tmp_path, detached=grant == "detached")
    if grant in {"goal", "other_task"}:
        agent.conversation_store.goals.create(
            {
                "thread_id": params.task_attributes["conversation_thread_id"],
                "task_id": params.task_id if grant == "goal" else "other-task",
                "objective": "继续核对",
            }
        )
    if grant in {"missing", "other_task"}:
        with pytest.raises(RuntimeRecoveryRequiredError):
            _bind_main_agent_authority(agent, params)
        assert len(repo.attempts_for_run(record["agent_run_id"])) == 1
        assert repo.get_agent_run(record["agent_run_id"])["status"] == "failed"
    else:
        bound = _bind_main_agent_authority(agent, params)
        assert bound.run_id == "original-turn"
        assert repo.get_attempt(bound.attempt_id)["attempt_generation"] == 2


def test_explicit_foreground_resume_and_stale_attempt_authorization(tmp_path):
    agent, repo, record, background = _failed_root(tmp_path)
    foreground = replace(background, source="gateway", request_id="new-user-turn")
    resumed = _bind_main_agent_authority(agent, foreground)
    outcome = repo.settle_agent_run(
        agent_run_id=record["agent_run_id"], attempt_id=resumed.attempt_id, status="failed"
    )
    assert outcome["settled"]
    with pytest.raises(RuntimeRecoveryRequiredError):
        repo.create_attempt(
            record["agent_run_id"], authorized_failed_attempt_id=record["attempt_id"]
        )
    current = repo.get_agent_run(record["agent_run_id"])
    assert current["status"] == "failed" and current["current_attempt_id"] == resumed.attempt_id
    assert [row["attempt_generation"] for row in repo.attempts_for_run(record["agent_run_id"])] == [
        1,
        2,
    ]


@pytest.mark.parametrize(
    "fault",
    [
        "",
        "epoch",
        "transport",
        "predecessor",
        "owner",
        "task",
        "run",
        "attempt",
        "cancelled",
        "closed",
    ],
)
def test_only_the_same_live_foreground_execution_can_resume_failed_root(tmp_path, fault):
    agent, repo, record, params = _failed_root(tmp_path)
    store = agent.conversation_store
    paths = gateway_paths(agent)
    thread_id = params.task_attributes["conversation_thread_id"]
    run_id = repo.get_agent_run(record["agent_run_id"])["run_id"]
    gateway_task = "gateway:" + run_id
    transport = {"execution_attempt_id": "foreground-attempt", "lease_epoch": 4}
    claim = store.claims.acquire(
        {
            "thread_id": thread_id,
            "task_id": gateway_task,
            "reason": "gateway_foreground_turn",
            "gateway_execution_identity": transport,
        }
    )
    assert claim is not None
    payload = {
        "id": run_id,
        "status": "processing",
        "turn_phase": "open",
        **transport,
        REQUEST_OWNER_KEY: asdict(OwnerIdentity.local_main()),
        "conversation_claim": {
            "schema_version": "gateway_conversation_claim.v1",
            "request_id": run_id,
            "thread_id": thread_id,
            "task_id": gateway_task,
        },
        "runtime_authority": {
            "schema_version": "gateway_runtime_authority.v1",
            "request_id": run_id,
            "gateway_execution_attempt_id": transport["execution_attempt_id"],
            "task_id": params.task_id,
            "run_id": run_id,
            "agent_run_id": record["agent_run_id"],
            "attempt_id": record["attempt_id"],
        },
    }
    if fault == "epoch":
        payload["lease_epoch"] += 1
    elif fault in {"transport", "predecessor"}:
        payload["runtime_authority"]["gateway_execution_attempt_id"] = "previous-transport"
        if fault == "predecessor":
            payload["active_turn_recovery"] = {
                "schema_version": "gateway_active_turn_recovery.v1",
                "request_id": run_id,
                "dead_execution_attempt_id": "previous-transport",
            }
    elif fault == "owner":
        payload[REQUEST_OWNER_KEY] = asdict(OwnerIdentity.provider_user("feishu", "other"))
    elif fault == "task":
        payload["runtime_authority"]["task_id"] = "other-task"
    elif fault == "run":
        payload["runtime_authority"]["agent_run_id"] = "other-agent"
    elif fault == "attempt":
        payload["runtime_authority"]["attempt_id"] = "previous-attempt"
    elif fault == "cancelled":
        payload["cancel_requested"] = True
    elif fault == "closed":
        payload["turn_phase"] = "closed"
    write_json_file_atomic(paths.processing / (run_id + ".json"), payload)
    if fault:
        with pytest.raises(RuntimeRecoveryRequiredError):
            _bind_main_agent_authority(agent, params)
        assert [row["attempt_id"] for row in repo.attempts_for_run(record["agent_run_id"])] == [
            record["attempt_id"]
        ]
    else:
        bound = _bind_main_agent_authority(agent, params)
        assert repo.get_attempt(bound.attempt_id)["attempt_generation"] == 2


def _terminal_handoff(agent, repo, record, params, *, fault=""):
    run_id = repo.get_agent_run(record["agent_run_id"])["run_id"]
    payload = {
        "schema_version": "gateway_terminal_request.v1",
        "id": run_id,
        "status": "failed",
        REQUEST_OWNER_KEY: asdict(OwnerIdentity.local_main()),
        "execution_attempt_id": "transport-end",
        "runtime_authority": {
            "schema_version": "gateway_runtime_authority.v1",
            "request_id": run_id,
            "gateway_execution_attempt_id": "transport-before"
            if fault in {"transport", "predecessor"}
            else "transport-end",
            "task_id": params.task_id,
            "run_id": run_id,
            "agent_run_id": record["agent_run_id"],
            "attempt_id": "prior-credential" if fault == "attempt" else record["attempt_id"],
        },
        "conversation_runtime": {
            "request_id": run_id,
            "thread_id": params.task_attributes["conversation_thread_id"],
            "task_id": params.task_id,
        },
        "terminal_response": {
            "id": run_id,
            "status": "failed",
            "foreground_work": {
                "foreground_ended": True,
                "work_pending": True,
                "wakeable_root": "unrelated" if fault == "task" else params.task_id,
            },
        },
    }
    if fault == "predecessor":
        payload["active_turn_recovery"] = {
            "schema_version": "gateway_active_turn_recovery.v1",
            "request_id": run_id,
            "dead_execution_attempt_id": "transport-before",
        }
    if fault == "no_handoff":
        del payload["terminal_response"]["foreground_work"]
    write_json_file_atomic(gateway_paths(agent).terminal / (run_id + ".json"), payload)


@pytest.mark.parametrize("fault", ["", "task", "attempt", "transport", "predecessor"])
def test_terminal_handoff_is_bound_to_the_exact_wakeable_root(tmp_path, fault):
    agent, repo, record, params = _failed_root(tmp_path)
    _terminal_handoff(agent, repo, record, params, fault=fault)
    if not fault:
        bound = _bind_main_agent_authority(agent, params)
        assert repo.get_attempt(bound.attempt_id)["attempt_generation"] == 2
    else:
        with pytest.raises(RuntimeRecoveryRequiredError):
            _bind_main_agent_authority(agent, params)
        assert len(repo.attempts_for_run(record["agent_run_id"])) == 1


@pytest.mark.parametrize("canonical_end", ["confirmed", "missing", "corrupt", "invalid_grant"])
def test_failed_foreground_claim_does_not_start_runner_and_preserves_unconfirmed_wake(
    tmp_path, canonical_end
):
    agent, repo, record, params = _failed_root(tmp_path)
    scheduler, calls = _scheduler(agent)
    if canonical_end != "missing":
        _terminal_handoff(agent, repo, record, params, fault="no_handoff")
        path = gateway_paths(agent).terminal / "original-turn.json"
        if canonical_end == "corrupt":
            path.write_bytes(b"{")
        if canonical_end == "invalid_grant":
            from agent_py_agent.agent.gateway_parts.io import read_json_snapshot

            payload = read_json_snapshot(path).payload
            payload["terminal_response"]["foreground_work"] = "damaged"
            write_json_file_atomic(path, payload)
    thread_id = params.task_attributes["conversation_thread_id"]
    signal = scheduler.store.wakes.raise_signal(
        {
            "thread_id": thread_id,
            "root_task_id": params.task_id,
            "reason": "subagent_runner_finished",
            "source_agent_id": "finished-child",
        }
    )
    request = {
        "thread_id": thread_id,
        "task_id": params.task_id,
        "reason": signal.reason,
        "wake_signal": signal,
    }
    assert (
        background_claim.run_claimed(runtime._background_claim_dependencies(scheduler), request)
        is None
    )
    assert not calls
    assert (scheduler.store.wakes.pending_one(signal.wake_signal_id) is None) == (
        canonical_end == "confirmed"
    )
    assert repo.get_agent_run(record["agent_run_id"])["current_attempt_id"] == record["attempt_id"]


@pytest.mark.parametrize(
    "case",
    [
        "applied",
        "partial",
        "unknown",
        "unknown_detached",
        "ordinary_failure",
        "late_receipt",
        "other_invocation",
        "unbound",
        "stopped",
        "expired",
        "changed_generation",
    ],
)
def test_background_compact_requires_the_same_claim_and_final_overflow(tmp_path, case):
    payload = {
        "status": "failed",
        "runtime_status": "failed"
        if case in {"ordinary_failure", "late_receipt"}
        else "context_overflow",
    }
    agent, repo, record, params = _failed_root(
        tmp_path, detached=case == "unknown_detached", closeout_payload=payload
    )
    run_id, attempt_id = record["agent_run_id"], record["attempt_id"]
    thread_id = params.task_attributes["conversation_thread_id"]
    claims = agent.conversation_store.claims
    claim = claims.acquire(
        {"thread_id": thread_id, "task_id": params.task_id, "reason": "background"}
    )
    binding = ClaimExecutionBinding(claims, thread_id, claim["claim_id"], claim["claim_scope_id"])
    if case in {"applied", "partial", "unknown", "unknown_detached"}:
        with repo.transaction() as conn:
            conn.execute(
                "INSERT INTO tool_operations(operation_id, agent_run_id, attempt_id, attempt_generation, "
                "tool_operation_generation, operation_type, status, handler_started_at, settled_at, "
                "outcome_json, created_at, updated_at) VALUES('original-op', ?, ?, 1, 1, "
                "'run_command', 'SUCCEEDED', 1, 2, ?, 1, 2)",
                (
                    run_id,
                    attempt_id,
                    json.dumps(
                        {"result": {"handler_executed": True, "effect_outcome": case.split("_")[0]}}
                    ),
                ),
            )
    elif case == "stopped":
        assert repo.publish_thread_stop([(thread_id, run_id, attempt_id)], "stop")
    elif case == "late_receipt":
        repo.append_event(
            event_type="agent_run.completed",
            task_run_id=record["task_run_id"],
            attempt_id=attempt_id,
            agent_run_id=run_id,
            payload={"status": "failed", "runtime_status": "context_overflow"},
        )

    with bind_claim_execution(binding):
        if case != "unbound":
            publish_claim_runtime_authority(
                {
                    "invocation_run_id": "different"
                    if case == "other_invocation"
                    else params.request_id,
                    "task_id": params.task_id,
                    "run_id": "original-turn",
                    "agent_run_id": run_id,
                    "attempt_id": attempt_id,
                }
            )
        if case == "expired":
            live = claims.load(thread_id, claim_scope_id=binding.claim_scope_id)
            write_json_file_atomic(
                claims.storage.background_claim_path(binding.claim_scope_id),
                {**live, "expires_at": 1},
            )
        if case == "changed_generation":
            successor = repo.create_attempt(run_id)
            with pytest.raises(RuntimeRecoveryRequiredError):
                repo.create_attempt(run_id, compact_predecessor_attempt_id=attempt_id)
            assert repo.get_agent_run(run_id)["current_attempt_id"] == successor["attempt_id"]
        elif case == "applied":
            resumed = _bind_main_agent_authority(agent, params)
            assert repo.get_attempt(resumed.attempt_id)["attempt_generation"] == 2
        else:
            if case == "stopped":
                error, evidence = RuntimeStopFenced, "已停止"
            elif case in {"partial", "unknown", "unknown_detached"}:
                error, evidence = RuntimeRecoveryRequiredError, "tool_operation"
            elif case in {"late_receipt", "ordinary_failure"}:
                error, evidence = RuntimeRecoveryRequiredError, "溢出回执"
            else:
                error, evidence = RuntimeRecoveryRequiredError, "没有当前代次"
            with pytest.raises(error, match=evidence):
                _bind_main_agent_authority(agent, params)
            assert len(repo.attempts_for_run(run_id)) == 1
    if case in {"applied", "partial", "unknown", "unknown_detached"}:
        op = repo.get_operation("original-op")
        assert op["attempt_id"] == attempt_id and op["status"] == "SUCCEEDED"
