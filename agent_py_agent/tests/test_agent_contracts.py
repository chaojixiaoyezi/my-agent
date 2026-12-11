from __future__ import annotations

import json

import pytest


@pytest.mark.parametrize("code", ["COMMAND_DANGEROUS_PATTERN_BLOCKED", "COMMAND_DESTRUCTIVE_DELETE_BLOCKED"])
def test_delete_recovery_discovers_real_tool_without_granting_authority(code: str) -> None:
    from agent_py_agent.agent.contracts.error_taxonomy import error_contract
    from agent_py_agent.agent.tooling.controlled_exec import ControlledExecTool

    contract = error_contract(code)
    hint = contract.recovery_hint
    assert len(hint) <= 500
    assert contract.category == "permission"
    assert contract.retryable is False
    assert contract.recommended_action == "change_strategy"
    assert "tool_search" in hint
    assert ControlledExecTool.model_spec.name in hint
    assert {"command", "cwd", "grant_id", "apply"} <= set(ControlledExecTool.model_spec.input_schema["properties"])
    assert "apply=false" in hint and "apply=true" in hint
    assert "工具可见" in hint and "已有覆盖目标的父级 grant" in hint
    assert "现有审批和路径限制" in hint
    assert "task_trash 是内部流程，不是工具名" in hint
    assert "未发现工具或缺少 grant" in hint
    assert "不要伪造授权" in hint
    assert "apply_patch" in hint and "*** Delete File" in hint


def test_delete_recovery_receipt_fields_match_real_controlled_exec_output() -> None:
    from agent_py_agent.agent.contracts.error_taxonomy import error_contract
    from agent_py_agent.agent.subagents.task_trash import TaskTrashMoveResult
    from agent_py_agent.agent.tooling.controlled_exec import _trash_payload

    payload = json.loads(_trash_payload(
        TaskTrashMoveResult(True, "source", "trash/source", "trash/manifest.jsonl"),
        "existing-grant", "delete_requires_task_trash",
    ))
    hint = error_contract("COMMAND_DESTRUCTIVE_DELETE_BLOCKED").recovery_hint
    assert payload["trash"]["moved"] is True
    assert payload["trash"]["manifest_ref"]
    assert "trash.moved=true" in hint and "trash.manifest_ref" in hint
    assert "trash_manifest_ref" not in hint


def test_error_taxonomy_classifies_failures_and_recommends_recovery() -> None:
    from agent_py_agent.agent.contracts.error_taxonomy import classify_error, error_contract

    path_error = classify_error("PATH_OUTSIDE_WORKSPACE: /tmp/other")
    assert path_error.code == "PATH_OUTSIDE_WORKSPACE"
    assert path_error.retryable is False
    assert "修正路径" in path_error.recovery_hint

    upstream = classify_error("MODEL_UPSTREAM_FAILED: timeout after 240 seconds")
    assert upstream.code == "MODEL_UPSTREAM_FAILED"
    assert upstream.retryable is True

    contract = error_contract("ARTIFACT_MISSING")
    assert contract.category == "artifact"
    assert contract.recommended_action == "read_artifact_ref"

    approval = classify_error("APPROVAL_REQUIRED: dangerous command blocked before execution")
    assert approval.code == "APPROVAL_REQUIRED"
    assert approval.retryable is False
    assert approval.recommended_action == "request_approval"
    assert "等待原审批结果" in approval.recovery_hint

    no_progress = error_contract("NO_PROGRESS")
    assert no_progress.category == "orchestration"
    assert no_progress.recommended_action == "change_strategy"

    incomplete = error_contract("MODEL_INCOMPLETE_RESPONSE")
    assert incomplete.category == "model"
    assert incomplete.retryable is True
    assert incomplete.recommended_action == "change_strategy"

    dangerous_command = error_contract("COMMAND_DANGEROUS_PATTERN_BLOCKED")
    assert dangerous_command.retryable is False
    assert "apply_patch" in dangerous_command.recovery_hint
    assert "*** Delete File" in dangerous_command.recovery_hint
    assert "task_trash" in dangerous_command.recovery_hint

    managed_delete = error_contract("COMMAND_DESTRUCTIVE_DELETE_BLOCKED")
    assert managed_delete.retryable is False
    assert managed_delete.recommended_action == "change_strategy"
    assert "rm/rmdir/unlink" in managed_delete.recovery_hint
    assert "apply_patch" in managed_delete.recovery_hint
    assert "task_trash" in managed_delete.recovery_hint


def test_error_taxonomy_requires_explicit_machine_code() -> None:
    from agent_py_agent.agent.contracts.error_taxonomy import classify_error

    timeout = classify_error("tool timed out while reading JSON schema documentation")
    assert timeout.code == "UNKNOWN_ERROR"

    explicit_timeout = classify_error("tool-timeout: while reading JSON schema documentation")
    assert explicit_timeout.code == "TOOL_TIMEOUT"

    mentioned_timeout = classify_error("The available taxonomy includes TOOL_TIMEOUT for reference.")
    assert mentioned_timeout.code == "UNKNOWN_ERROR"

    keyed_timeout = classify_error("error_code=TOOL_TIMEOUT message=while reading docs")
    assert keyed_timeout.code == "TOOL_TIMEOUT"

    finding_timeout = classify_error("runtime gate denied: findings=TOOL_TIMEOUT")
    assert finding_timeout.code == "TOOL_TIMEOUT"

    generic_schema = classify_error("report mentions schema and path as documentation headings")
    assert generic_schema.code == "UNKNOWN_ERROR"


def test_error_taxonomy_uses_explicit_codes_only() -> None:
    from agent_py_agent.agent.contracts.error_taxonomy import (
        classify_error,
        tool_failure_taxonomy,
    )

    assert classify_error("ARTIFACT_MISSING: schema doc has no rows").code == "ARTIFACT_MISSING"
    assert classify_error("write-forbidden: cannot write target").code == "WRITE_FORBIDDEN"
    assert classify_error("TOOL_UNAVAILABLE: magic_search").code == "TOOL_UNAVAILABLE"
    assert classify_error("TOOL_TIMEOUT: retry later").code == "TOOL_TIMEOUT"
    assert classify_error("RATE_LIMITED: HTTP 429").code == "RATE_LIMITED"
    persona_rate = classify_error("PERSONA_UPDATE_RATE_LIMITED: retry later")
    assert persona_rate.code == "PERSONA_UPDATE_RATE_LIMITED"
    assert persona_rate.retryable is True
    assert persona_rate.recommended_action == "retry_after_backoff"
    assert classify_error("QUOTA_EXCEEDED: provider quota").code == "QUOTA_EXCEEDED"
    provider_quota = classify_error("PROVIDER_QUOTA_EXHAUSTED: token plan exhausted")
    assert provider_quota.code == "PROVIDER_QUOTA_EXHAUSTED"
    assert provider_quota.retryable is False
    assert provider_quota.recommended_action == "switch_backend"
    assert classify_error("MAINTENANCE: service window").code == "MAINTENANCE"
    assert classify_error("请求超时，请稍后重试").code == "UNKNOWN_ERROR"

    taxonomy = tool_failure_taxonomy()
    assert taxonomy == sorted(taxonomy)
    assert {
        "RATE_LIMITED",
        "QUOTA_EXCEEDED",
        "PROVIDER_QUOTA_EXHAUSTED",
        "MAINTENANCE",
    }.issubset(taxonomy)


def test_run_state_machine_dispatch_closeout_and_recovery_decisions() -> None:
    from agent_py_agent.agent.contracts.state_machine import (
        RunStateFacts,
        can_closeout,
        can_dispatch,
        recovery_decision,
    )

    assert can_dispatch(RunStateFacts(status="PLANNING")) is True
    assert can_dispatch(RunStateFacts(status="RUNNING")) is False
    assert can_dispatch(RunStateFacts(status="DONE", verification_status="VERIFIED")) is False
    assert can_dispatch(RunStateFacts(status="FAILED"), force=True) is True
    assert can_dispatch(RunStateFacts(status="DONE", verification_status="VERIFIED"), force=True) is False
    assert can_closeout(RunStateFacts(status="DONE", verification_status="VERIFIED")) is True
    assert can_closeout(RunStateFacts(status="DONE", verification_status="UNVERIFIED")) is True

    blocked = recovery_decision(RunStateFacts(status="BLOCKED", failure_type="TOOL_UNAVAILABLE"))
    assert blocked.action == "request_capability"
    assert blocked.allow_new_run is False

    approval = recovery_decision(RunStateFacts(status="FAILED", failure_type="APPROVAL_REQUIRED"))
    assert approval.action == "request_approval"
    assert approval.secondary_action == "stop"
    assert approval.allow_new_run is False

    no_progress = recovery_decision(RunStateFacts(status="BLOCKED", failure_type="NO_PROGRESS"))
    assert no_progress.action == "change_strategy"
    assert no_progress.secondary_action == "stop"
    assert no_progress.allow_new_run is False

    failed = recovery_decision(RunStateFacts(status="FAILED", attempts=3, max_attempts=3))
    assert failed.action == "takeover"
    assert failed.allow_new_run is True


def test_run_state_machine_warns_and_uses_structured_recovery_actions(caplog) -> None:
    from agent_py_agent.agent.contracts.state_machine import (
        RunStateFacts,
        can_repair,
        recovery_decision,
    )

    staged = recovery_decision(RunStateFacts(status="BLOCKED", failure_type="STAGED_JSON_INVALID"))
    assert staged.action == "repair_structured_checkpoint_json"
    assert staged.reason == "blocked_staged_json_invalid"

    evidence = recovery_decision(RunStateFacts(status="BLOCKED", failure_type="EVIDENCE_CLAIM_UNSOURCED"))
    assert evidence.action == "repair_evidence_refs"
    assert evidence.reason == "blocked_evidence_claim_unsourced"

    assert can_repair(RunStateFacts(status="BLOCKED", attempts=1, max_attempts=2)) is True
    assert can_repair(RunStateFacts(status="BLOCKED", attempts=2, max_attempts=2)) is False
    exhausted = recovery_decision(RunStateFacts(status="BLOCKED", attempts=2, max_attempts=2))
    assert exhausted.action == "takeover"
    assert exhausted.allow_new_run is True

    paused = recovery_decision(RunStateFacts(status="PAUSED", failure_type="UNKNOWN_ERROR"))
    assert (paused.action, paused.reason, paused.allow_new_run) == ("wait", "paused", False)
    assert can_repair(RunStateFacts(status="PAUSED", attempts=0, max_attempts=2)) is False
    with caplog.at_level("WARNING"):
        unknown = recovery_decision(RunStateFacts(status="UNREGISTERED_STATUS", failure_type="UNKNOWN_ERROR"))
    assert unknown.action == "manual_review"
    assert "unhandled recovery state" not in caplog.text


def test_run_state_machine_handles_normal_terminal_and_verification_states_without_warning(caplog) -> None:
    from agent_py_agent.agent.contracts.state_machine import RunStateFacts, recovery_decision

    with caplog.at_level("WARNING"):
        cancelled = recovery_decision(RunStateFacts(status="CANCELLED", failure_type="CANCELLED"))
        abandoned = recovery_decision(RunStateFacts(status="ABANDONED", failure_type="UNKNOWN_ERROR"))
        verifying = recovery_decision(RunStateFacts(status="VERIFYING", failure_type="UNKNOWN_ERROR"))
        done = recovery_decision(
            RunStateFacts(status="DONE", verification_status="UNVERIFIED", failure_type="UNKNOWN_ERROR")
        )

    assert cancelled.action == "stop" and cancelled.allow_new_run is True
    assert abandoned.action == "stop" and abandoned.allow_new_run is True
    assert verifying.action == "manual_review"
    assert done.action == "closeout"
    assert "unhandled recovery state" not in caplog.text


def test_run_state_snapshot_from_task_like_object() -> None:
    from types import SimpleNamespace

    from agent_py_agent.agent.contracts.state_machine import run_state_snapshot_from_task

    snapshot = run_state_snapshot_from_task(
        SimpleNamespace(
            id="run-1",
            status="TIMEOUT",
            verification_status="UNVERIFIED",
            runner_last_error="tool timed out after 240 seconds",
            runner_attempts="2",
        )
    )

    assert snapshot["run_id"] == "run-1"
    assert snapshot["schema_version"] == "state_machine.v1"
    assert snapshot["status"] == "TIMEOUT"
    assert snapshot["verification_status"] == "UNVERIFIED"
    assert snapshot["failure_type"] == "UNKNOWN_ERROR"
    assert snapshot["can_dispatch"] is False
    assert snapshot["can_closeout"] is False
    assert snapshot["recovery_decision"]["action"] == "repair"


def test_run_state_snapshot_keeps_structured_subagent_failure_types() -> None:
    from types import SimpleNamespace

    from agent_py_agent.agent.contracts.state_machine import (
        RunStateFacts,
        recovery_decision,
        run_state_snapshot_from_task,
    )

    timeout = run_state_snapshot_from_task(
        SimpleNamespace(
            id="run-timeout",
            status="TIMEOUT",
            verification_status="UNVERIFIED",
            channel_status="OK",
            failure_type="runner_timeout",
            runner_attempts="1",
            runner_max_attempts="3",
        )
    )
    assert timeout["failure_type"] == "RUNNER_TIMEOUT"
    assert timeout["recovery_decision"]["action"] == "repair"

    missing_evidence = run_state_snapshot_from_task(
        SimpleNamespace(
            id="run-evidence",
            status="BLOCKED",
            verification_status="UNVERIFIED",
            channel_status="OK",
            failure_type="missing_evidence",
            runner_attempts="0",
            runner_max_attempts="2",
        )
    )
    assert missing_evidence["failure_type"] == "MISSING_EVIDENCE"
    assert missing_evidence["recovery_decision"]["action"] == "repair_evidence_refs"

    no_progress = recovery_decision(RunStateFacts(status="BLOCKED", failure_type="no_progress_fuse"))
    assert no_progress.action == "change_strategy"
    assert no_progress.secondary_action == "stop"

    free_text = recovery_decision(RunStateFacts(status="BLOCKED", failure_type="please approve this run"))
    assert free_text.action == "repair"
    assert free_text.reason == "repairable_failure"


def test_idempotency_contract_stable_keys_and_operation_shapes() -> None:
    from agent_py_agent.agent.contracts.idempotency import idempotency_key, operation_id

    left = idempotency_key(
        "create_subagents",
        {
            "parent_run_id": "root",
            "role": "worker",
            "goal": "写 index.html",
            "write_roots": ["/tmp/a", "/tmp/b"],
            "metadata": {"b": 2, "a": 1},
        },
    )
    right = idempotency_key(
        "create_subagents",
        {
            "metadata": {"a": 1, "b": 2},
            "write_roots": ["/tmp/a", "/tmp/b"],
            "goal": "写 index.html",
            "role": "worker",
            "parent_run_id": "root",
        },
    )

    assert left == right
    assert left.startswith("idem:create_subagents:")
    assert operation_id("compact_apply", {"plan_id": "plan-1", "scope": {"task_id": "t1"}}).startswith(
        "op:compact_apply:"
    )


def test_idempotency_key_is_stable_and_reuses_existing_ids() -> None:
    from agent_py_agent.agent.contracts.idempotency import decide_idempotency, idempotency_key

    left = {"target": "artifact://report", "args": {"b": 2, "a": 1}}
    right = {"args": {"a": 1, "b": 2}, "target": "artifact://report"}

    assert idempotency_key("artifact_write", left) == idempotency_key("artifact_write", right)
    decision = decide_idempotency("artifact_write", right, existing_ids=["write-1"])

    assert decision.action == "reuse_existing"
    assert decision.existing_ids == ["write-1"]
