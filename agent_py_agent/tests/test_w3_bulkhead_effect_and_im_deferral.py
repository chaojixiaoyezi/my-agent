"""W3 隔离舱副作用分类、IM 容量延后与恢复/Owner 瞬态退避测试。"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agent_py_agent.agent.agent_core.tool_loop import closeout
from agent_py_agent.agent.agent_core.tool_loop.round_execution import (
    ToolRoundExecutionRequest,
    _compact_deferred_result,
    _input_pending_deferred_result,
    _input_probe_failed_result,
    _runtime_transition_deferred_result,
    execute_tool_round,
)
from agent_py_agent.agent.backends import ModelResponse
from agent_py_agent.agent.conversation import im_delegation
from agent_py_agent.agent.conversation.background_execution import BackgroundCapacityDeferred
from agent_py_agent.agent.gateway_parts import io as gateway_io
from agent_py_agent.agent.gateway_parts import recovery, request_worker
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import GatewayClaim, ensure_gateway_folders
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.schema import runtime_db_path
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.agent.subagents.services.persistence.owner_capacity import (
    OwnerCapacityUnavailable,
)
from agent_py_agent.agent.subagents.services.persistence.run_index import (
    SubagentRunIndexUnavailable,
)
from agent_py_agent.agent.tooling.executor import ToolExecution
from agent_py_agent.agent.tooling.runtime_contracts import ToolCall, ToolFailureFacts, ToolResult
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.tests._tool_runtime_harness import (
    make_test_model_spec,
    make_test_protocol_snapshot,
    make_test_runtime_policy,
    runtime_snapshot_for_model_specs,
)


def _call(tool_name: str, call_id: str) -> ToolCall:
    return ToolCall(
        call_id=call_id,
        tool_name=tool_name,
        arguments={},
        source_protocol="native",
        schema_hash="sha256:test",
        run_id="run-w3-b",
        turn_id="turn-w3-b",
        attempt_id="attempt-w3-b",
    )


def test_bulkhead_distinguishes_readonly_and_pre_handler_from_mutating_crash():
    snapshot = runtime_snapshot_for_model_specs(
        (make_test_model_spec("read_probe"), make_test_model_spec("write_probe")),
        policies={
            "read_probe": make_test_runtime_policy("read_only", concurrency_mode="parallel_safe"),
            "write_probe": make_test_runtime_policy("mutating", concurrency_mode="serial"),
        },
    )
    params = SimpleNamespace(
        request_id="req-b",
        run_id="run-w3-b",
        task_id="task-w3-b",
        tool_protocol_snapshot=make_test_protocol_snapshot(),
        tool_runtime_snapshot=snapshot,
        effective_on_chunk=None,
        tool_context=[],
        cancellation_token=None,
    )
    records = []

    def execute_one(work):
        raise RuntimeError(f"boom sk-secret1234567890abcdef {work.call.tool_name}")

    request = ToolRoundExecutionRequest(
        agent=SimpleNamespace(config=SimpleNamespace(auto_save_memory=False)),
        params=params,
        tool_rounds=1,
        response=ModelResponse(text="bulkhead", backend="test"),
        calls=[_call("read_probe", "c-read"), _call("write_probe", "c-write")],
        execute_one=execute_one,
        record_one=records.append,
    )
    execute_tool_round(request)

    rec_by_id = {rec.call.call_id: rec for rec in records}
    assert rec_by_id["c-read"].result.effect_outcome == "not_started"
    assert rec_by_id["c-read"].result.handler_executed is False
    assert "sk-secret1234567890abcdef" not in rec_by_id["c-read"].result.output

    assert rec_by_id["c-write"].result.effect_outcome == "unknown"
    assert rec_by_id["c-write"].result.handler_executed is True

    probe = _call("read_probe", "c-probe")
    probe_err = _input_probe_failed_result(probe, error=RuntimeError("boom sk-secret1234567890abcdef"))
    assert probe_err.error_code == "TOOL_RUNTIME_ERROR"
    assert probe_err.reported_error_code == "TURN_INPUT_PROBE_FAILED"
    assert probe_err.effect_outcome == "not_started" and probe_err.handler_executed is False
    assert "sk-secret1234567890abcdef" not in probe_err.output

    for fn in (_input_pending_deferred_result, _compact_deferred_result, _runtime_transition_deferred_result):
        deferred = fn(probe)
        assert deferred.effect_outcome == "not_started" and deferred.handler_executed is False

    assert closeout.unknown_outcome_runtime_reason(("write_probe", "INTERNAL_ERROR", "unknown", False, "mutating")) == "REPEATED_TOOL_FAILURE"
    assert closeout.unknown_outcome_runtime_reason(("read_probe", "INTERNAL_ERROR", "unknown", True, "read_only")) == "REPEATED_TOOL_FAILURE"
    assert closeout.unknown_outcome_runtime_reason(("write_probe", "INTERNAL_ERROR", "unknown", True, "mutating")) == "TOOL_OPERATION_OUTCOME_UNKNOWN"


@pytest.mark.parametrize(
    "error_code",
    [
        "SUBAGENT_CAPACITY_EXCEEDED",
        "SUBAGENT_CAPACITY_UNAVAILABLE",
        "RUNTIME_DB_RECOVERY_DEFERRED",
        "TOOL_OPERATION_BUSY_CONFLICT",
        "TOOL_OPERATION_IN_FLIGHT",
        "RUNTIME_DATABASE_BUSY",
    ],
)
def test_im_delegation_defers_all_transient_child_creation_refusals(error_code):
    agent = _delegation_agent(error_code=error_code, retryable=False)
    params = _delegation_params(agent)
    with pytest.raises(BackgroundCapacityDeferred):
        im_delegation._start_child(agent, params, SimpleNamespace(task_id="t1", goal="do work"), ["skill-1"])


def test_im_delegation_honors_retryable_flag_and_rejects_permanent_error():
    retryable_agent = _delegation_agent(error_code="TEMPORARY_GATE_LOCK", retryable=True)
    with pytest.raises(BackgroundCapacityDeferred):
        im_delegation._start_child(
            retryable_agent,
            _delegation_params(retryable_agent),
            SimpleNamespace(task_id="t2", goal="do work"),
            ["skill-1"],
        )

    perm_agent = _delegation_agent(error_code="SUBAGENT_FORBIDDEN", retryable=False)
    with pytest.raises(DataCorruptionError):
        im_delegation._start_child(
            perm_agent,
            _delegation_params(perm_agent),
            SimpleNamespace(task_id="t3", goal="do work"),
            ["skill-1"],
        )


def _delegation_agent(*, error_code: str, retryable: bool) -> SimpleNamespace:
    snapshot = runtime_snapshot_for_model_specs(
        (make_test_model_spec("create_subagents"), make_test_model_spec("read_file")),
        policies={
            "create_subagents": make_test_runtime_policy("mutating"),
            "read_file": make_test_runtime_policy("read_only"),
        },
    )

    def execute_tool(call, **_kwargs):
        extra_meta = {"reported_error_code": error_code} if error_code == "RUNTIME_DATABASE_BUSY" else {}
        if retryable:
            extra_meta["retryable"] = True
        result = ToolResult.failed(
            call,
            "deferred",
            error_code=error_code,
            failure_stage="runtime_gate",
            facts=ToolFailureFacts(
                effect_outcome="not_started",
                handler_executed=False,
                metadata=extra_meta,
            ),
        )
        return ToolExecution(call=call, decision=None, result=result, states=())

    agent = SimpleNamespace(
        tools=SimpleNamespace(execute_tool=execute_tool),
        subagents=SimpleNamespace(runtime_db=None),
    )
    agent._current_run_params = SimpleNamespace(host_channel_actor=None, _snapshot=snapshot)
    return agent


def _delegation_params(agent: SimpleNamespace) -> SimpleNamespace:
    snapshot = agent._current_run_params._snapshot
    return SimpleNamespace(
        tool_runtime_snapshot=snapshot,
        tool_protocol_snapshot=make_test_protocol_snapshot(),
        run_id="run-im",
        attempt_id="att-im",
        task_id="t-im",
        task_attributes={"conversation_thread_id": "thr-im"},
        cancellation_token=SimpleNamespace(raise_if_cancelled=lambda: None),
        agent_role="",
        context_scope="default",
        run_scope=SimpleNamespace(to_dict=lambda: {"scope": "main"}),
    )


def _seed_runtime_attempt(
    db_path: Path,
    request_id: str,
    *,
    ops: list[tuple[str, str]] = (),
) -> tuple[RuntimeRepository, dict[str, str]]:
    repo = RuntimeRepository(db_path)
    task = repo.create_task(owner_id="owner", task_id=request_id, thread_id="thr", title="t")
    task_run = repo.create_task_run(task_id=task["task_id"], status="running")
    agent_run = repo.create_agent_run(task_run_id=task_run["task_run_id"], role="main", run_id=request_id)
    attempt = repo.create_attempt(agent_run["agent_run_id"])
    for op_type, state in ops:
        op = repo.create_tool_operation(
            agent_run_id=agent_run["agent_run_id"],
            attempt_id=attempt["attempt_id"],
            operation_type=op_type,
        )
        if state in {"EXECUTING", "SUCCEEDED"}:
            repo.mark_operation_executing(op["operation_id"])
        if state == "SUCCEEDED":
            repo.settle_operation(
                op["operation_id"],
                "SUCCEEDED",
                details={"resolved_effect": "read_only" if op_type == "read_file" else "mutating"},
            )
    return repo, {
        "request_id": request_id,
        "task_id": task["task_id"],
        "agent_run_id": agent_run["agent_run_id"],
        "attempt_id": attempt["attempt_id"],
        "run_id": request_id,
    }


def test_stale_model_wait_requeues_non_mutating_and_fails_closed_for_mutating_or_cross_owner(tmp_path):
    root = tmp_path / "gw-home"
    feishu_owner = OwnerIdentity.provider_user("feishu", "u-feishu")
    feishu_home = resolve_owner_home(root, feishu_owner)
    main_home = resolve_owner_home(root, OwnerIdentity.local_main())
    main_repo, _ = _seed_runtime_attempt(runtime_db_path(main_home.home_dir), "req-empty-main")

    # 1. local/main with read-only op safely confirms no mutating ops
    snapshot = runtime_snapshot_for_model_specs(
        (make_test_model_spec("read_file"),),
        policies={"read_file": make_test_runtime_policy("read_only")},
    )
    agent = SimpleNamespace(
        home_paths=SimpleNamespace(root=root),
        config=SimpleNamespace(
            owner_provider="local",
            owner_kind="main",
            gateway_per_user_owner_scoping=True,
        ),
        tools=SimpleNamespace(runtime_snapshot=lambda: snapshot),
        subagents=SimpleNamespace(runtime_db=main_repo),
    )
    ctx = SimpleNamespace(agent=agent)
    _, ro_auth = _seed_runtime_attempt(
        runtime_db_path(main_home.home_dir),
        "req-ro-main",
        ops=[("read_file", "SUCCEEDED")],
    )
    req_ro = {
        "id": "req-ro-main",
        "execution_attempt_id": "exec-1",
        "lease_epoch": 1,
        "runtime_authority": {
            "schema_version": "gateway_runtime_authority.v1",
            "gateway_execution_attempt_id": "exec-1",
            **ro_auth,
        },
        "conversation_runtime": {**ro_auth, "task_path": str(main_home.home_dir / "t")},
    }
    assert recovery._model_wait_has_no_mutating_operations("req-ro-main", req_ro, ctx) is True

    # 2. Scoped Feishu owner with read-only ops safely confirms True; active write_file MUST fail closed
    _, feishu_ro_auth = _seed_runtime_attempt(
        runtime_db_path(feishu_home.home_dir),
        "req-feishu-ro",
        ops=[("read_file", "SUCCEEDED")],
    )
    req_feishu_ro = {
        "id": "req-feishu-ro",
        "execution_attempt_id": "exec-fro",
        "user_id": "u-feishu",
        "metadata": {"channel": "feishu", "user_id": "u-feishu"},
        "runtime_authority": {
            "schema_version": "gateway_runtime_authority.v1",
            "gateway_execution_attempt_id": "exec-fro",
            **feishu_ro_auth,
        },
        "conversation_runtime": {**feishu_ro_auth, "task_path": str(feishu_home.home_dir / "t")},
    }
    assert recovery._model_wait_has_no_mutating_operations("req-feishu-ro", req_feishu_ro, ctx) is True

    _, fw_auth = _seed_runtime_attempt(
        runtime_db_path(feishu_home.home_dir),
        "req-feishu-write",
        ops=[("write_file", "EXECUTING")],
    )
    req_feishu = {
        "id": "req-feishu-write",
        "execution_attempt_id": "exec-fw",
        "user_id": "u-feishu",
        "metadata": {"channel": "feishu", "user_id": "u-feishu"},
        "runtime_authority": {
            "schema_version": "gateway_runtime_authority.v1",
            "gateway_execution_attempt_id": "exec-fw",
            **fw_auth,
        },
        "conversation_runtime": {**fw_auth, "task_path": str(feishu_home.home_dir / "t")},
    }
    assert recovery._model_wait_has_no_mutating_operations("req-feishu-write", req_feishu, ctx) is False

    # 3. Missing authority & missing main_run fails closed
    req_missing = {"id": "req-unknown"}
    assert recovery._model_wait_has_no_mutating_operations("req-unknown", req_missing, ctx) is False


def test_provider_transient_resume_delays_honor_config_overrides():
    cfg = SimpleNamespace(
        provider_transient_turn_resume_delays_seconds=[7.0, 21.0, 42.0],
        model_retry_jitter_ratio=0.0,
    )
    assert recovery._provider_transient_resume_delay(1, config=cfg) == 7.0
    assert recovery._provider_transient_resume_delay(2, config=cfg) == 21.0
    assert recovery._provider_transient_resume_delay(9, config=cfg) == 42.0
    assert recovery._jittered_delay(20.0, config=cfg) == 20.0
    mock_cfg = MagicMock()
    assert recovery._provider_transient_resume_delay(1, config=mock_cfg) == 30.0


def test_request_worker_owner_resolution_defers_with_pacing_and_terminates_at_cap(tmp_path):
    sqlite_busy = sqlite3.OperationalError("database is locked")
    sqlite_busy.sqlite_errorcode = 5
    explicit_cause = RuntimeError("init failed")
    explicit_cause.__cause__ = sqlite_busy

    implicit_only = RuntimeError("implicit context only")
    implicit_only.__context__ = SubagentRunIndexUnavailable("busy")
    assert implicit_only.__cause__ is None

    assert request_worker._is_transient_owner_resolution_error(SubagentRunIndexUnavailable("busy")) is True
    assert request_worker._is_transient_owner_resolution_error(OwnerCapacityUnavailable("busy")) is True
    assert request_worker._is_transient_owner_resolution_error(BlockingIOError("lock")) is True
    assert request_worker._is_transient_owner_resolution_error(explicit_cause) is True
    assert request_worker._is_transient_owner_resolution_error(implicit_only) is False
    assert request_worker._is_transient_owner_resolution_error(ValueError("bad schema")) is False

    feishu_owner = OwnerIdentity.provider_user("feishu", "u-1")

    class _FailingPool:
        def get(self, _owner):
            raise SubagentRunIndexUnavailable("cold index busy")

        def acquire_pinned(self, _owner, *, foreground):
            assert foreground is True
            raise SubagentRunIndexUnavailable("cold index busy")

    gw_root = tmp_path / "gw-q"
    agent = SimpleNamespace(
        root=gw_root,
        home_paths=SimpleNamespace(root=gw_root),
        conversation_store=None,
        config=SimpleNamespace(
            owner_provider="local",
            owner_kind="main",
            gateway_workspace="gw-q",
            gateway_per_user_owner_scoping=True,
            provider_transient_turn_resume_delays_seconds=[2.0, 5.0, 15.0],
            model_retry_jitter_ratio=0.0,
        ),
        _owner_pool=_FailingPool(),
    )
    with pytest.raises(SubagentRunIndexUnavailable):
        request_worker._resolve_request_agent_for_owner(agent, feishu_owner)

    # Full claim loop requeues 3 times with future not_before_at backoff, then converges to OWNER_SCOPE_UNAVAILABLE
    paths = gateway_paths_from_root(gw_root)
    ensure_gateway_folders(paths)
    req_id = "req-feishu-cold"
    proc = paths.processing / f"{req_id}.json"
    pending_path = paths.inbox / f"{req_id}.json"
    body = {
        "schema_version": "gateway_request.v1",
        "id": req_id,
        "kind": "ask",
        "status": "processing",
        "user_id": "u-1",
        "prompt": "hello",
        "execution_attempt_id": "exec-1",
        "lease_epoch": 1,
        "lease_owner": "w1",
        "metadata": {"channel": "feishu", "user_id": "u-1"},
    }
    body["request_fingerprint_schema"] = gateway_io.GATEWAY_REQUEST_FINGERPRINT_SCHEMA
    body["request_fingerprint"] = gateway_io.gateway_request_fingerprint(body, req_id)

    def _run_claim(record: dict) -> bool | None:
        proc.write_text(json.dumps(record))
        gen = request_worker._process_claimed_gateway_request_path_steps(
            agent,
            paths,
            proc,
            "w1",
            claim=GatewayClaim(
                path=proc,
                request_id=req_id,
                execution_attempt_id=str(record["execution_attempt_id"]),
                lease_epoch=int(record["lease_epoch"]),
                lease_owner="w1",
            ),
        )
        try:
            while True:
                next(gen)
        except StopIteration as stop:
            return stop.value

    current = dict(body)
    for expected_retry in range(1, 4):
        before = time.time()
        assert _run_claim(current) is True
        assert pending_path.is_file()
        assert not (paths.terminal / f"{req_id}.json").exists()
        requeued = json.loads(pending_path.read_text())
        assert requeued["owner_resolution_retry_count"] == expected_retry
        assert float(requeued["not_before_at"]) > before
        assert request_worker._request_deferred_until_later(
            request_worker._PendingGatewayRequest(pending_path, requeued)
        ) is True
        pending_path.unlink()
        requeued.update(
            status="processing",
            execution_attempt_id=f"exec-{expected_retry + 1}",
            lease_epoch=expected_retry + 1,
            lease_owner="w1",
        )
        current = requeued

    assert _run_claim(current) is True
    terminal_file = paths.terminal / f"{req_id}.json"
    assert terminal_file.is_file()
    terminal_record = json.loads(terminal_file.read_text())
    assert terminal_record["status"] == "failed"
    assert terminal_record["terminal_response"]["error_code"] == "OWNER_SCOPE_UNAVAILABLE"

    # PoolCapacityExceededError retains uncapped immediate capacity requeue without owner_resolution_retry_count
    class _PoolCapFull:
        def acquire_pinned(self, _owner, *, foreground):
            assert foreground is True
            raise request_worker.PoolCapacityExceededError("pool full")

    cap_agent = SimpleNamespace(**{**vars(agent), "_owner_pool": _PoolCapFull()})
    cap_id = "req-feishu-pool-cap"
    cap_proc = paths.processing / f"{cap_id}.json"
    cap_body = {**body, "id": cap_id}
    cap_body["request_fingerprint"] = gateway_io.gateway_request_fingerprint(cap_body, cap_id)
    cap_proc.write_text(json.dumps(cap_body))
    cap_gen = request_worker._process_claimed_gateway_request_path_steps(
        cap_agent,
        paths,
        cap_proc,
        "w1",
        claim=GatewayClaim(
            path=cap_proc,
            request_id=cap_id,
            execution_attempt_id="exec-1",
            lease_epoch=1,
            lease_owner="w1",
        ),
    )
    try:
        while True:
            next(cap_gen)
    except StopIteration as stop:
        assert stop.value is True
    cap_requeued = json.loads((paths.inbox / f"{cap_id}.json").read_text())
    assert "not_before_at" not in cap_requeued
    assert "owner_resolution_retry_count" not in cap_requeued
