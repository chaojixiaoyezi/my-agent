from __future__ import annotations

from types import SimpleNamespace


def test_run_state_snapshot_projects_running_without_progress_to_waiting_for_local_progress():
    from agent_py_agent.agent.contracts.state_machine import run_state_snapshot_from_task

    task = SimpleNamespace(
        id="run-1",
        status="RUNNING",
        verification_status="UNVERIFIED",
        channel_status="OK",
        has_progress=False,
    )

    snapshot = run_state_snapshot_from_task(task)

    assert snapshot["lifecycle_phase"] == "WAITING_FOR_LOCAL_PROGRESS"
    assert snapshot["recovery_decision"]["action"] == "wait_for_local_progress"
    assert snapshot["can_closeout"] is False


def test_run_state_snapshot_projects_done_without_machine_acceptance_to_done():
    from agent_py_agent.agent.contracts.state_machine import run_state_snapshot_from_task

    task = SimpleNamespace(
        id="run-2",
        status="DONE",
        verification_status="UNVERIFIED",
        channel_status="OK",
        has_progress=True,
    )

    snapshot = run_state_snapshot_from_task(task)

    assert snapshot["lifecycle_phase"] == "DONE"
    assert snapshot["recovery_decision"]["action"] == "closeout"
    assert snapshot["can_closeout"] is True


def test_run_state_snapshot_projects_broken_channel_to_blocked():
    from agent_py_agent.agent.contracts.state_machine import run_state_snapshot_from_task

    task = SimpleNamespace(
        id="run-3",
        status="DONE",
        verification_status="VERIFIED",
        channel_status="BROKEN",
        has_progress=True,
    )

    snapshot = run_state_snapshot_from_task(task)

    assert snapshot["channel_status"] == "BROKEN"
    assert snapshot["lifecycle_phase"] == "BLOCKED"
    assert snapshot["recovery_decision"]["action"] == "repair_channel"
    assert snapshot["can_closeout"] is False


def test_run_state_snapshot_projects_verified_done_to_done():
    from agent_py_agent.agent.contracts.state_machine import run_state_snapshot_from_task

    task = SimpleNamespace(
        id="run-4",
        status="DONE",
        verification_status="VERIFIED",
        channel_status="OK",
        has_progress=True,
    )

    snapshot = run_state_snapshot_from_task(task)

    assert snapshot["lifecycle_phase"] == "DONE"
    assert snapshot["recovery_decision"]["action"] == "closeout"
    assert snapshot["can_closeout"] is True


def test_run_state_snapshot_ignores_legacy_verification_value_for_done():
    from agent_py_agent.agent.contracts.state_machine import run_state_snapshot_from_task

    task = SimpleNamespace(
        id="run-legacy-verification",
        status="DONE",
        verification_status="FAILED",
        channel_status="OK",
        has_progress=True,
    )

    snapshot = run_state_snapshot_from_task(task)

    assert snapshot["lifecycle_phase"] == "DONE"
    assert snapshot["recovery_decision"]["action"] == "closeout"
    assert snapshot["can_closeout"] is True


def test_run_state_snapshot_does_not_promote_previous_planned_status_alias():
    from agent_py_agent.agent.contracts.state_machine import run_state_snapshot_from_task

    task = SimpleNamespace(
        id="run-planned",
        status="PLANNED",
        verification_status="UNVERIFIED",
        channel_status="OK",
        has_progress=True,
    )

    snapshot = run_state_snapshot_from_task(task)

    assert snapshot["status"] == "BLOCKED"
    assert snapshot["raw_status"] == "PLANNED"
    assert snapshot["status_protocol_error"] == "STATE_STATUS_INVALID"
    assert snapshot["lifecycle_phase"] == "BLOCKED"
    assert snapshot["can_dispatch"] is False
    assert snapshot["recovery_decision"]["action"] == "manual_review"


def test_run_state_snapshot_does_not_promote_completed_alias_to_done():
    from agent_py_agent.agent.contracts.state_machine import run_state_snapshot_from_task

    task = SimpleNamespace(
        id="run-completed-alias",
        status="COMPLETED",
        verification_status="VERIFIED",
        channel_status="OK",
        has_progress=True,
    )

    snapshot = run_state_snapshot_from_task(task)

    assert snapshot["status"] == "BLOCKED"
    assert snapshot["raw_status"] == "COMPLETED"
    assert snapshot["status_protocol_error"] == "STATE_STATUS_INVALID"
    assert snapshot["lifecycle_phase"] == "BLOCKED"
    assert snapshot["can_closeout"] is False
    assert snapshot["recovery_decision"]["action"] == "manual_review"


def test_run_state_snapshot_does_not_promote_lowercase_protocol_text():
    from agent_py_agent.agent.contracts.state_machine import run_state_snapshot_from_task

    task = SimpleNamespace(
        id="run-lowercase-done",
        status="done",
        verification_status="verified",
        channel_status="ok",
        has_progress=True,
    )

    snapshot = run_state_snapshot_from_task(task)

    assert snapshot["status"] == "BLOCKED"
    assert snapshot["verification_status"] == "UNVERIFIED"
    assert snapshot["channel_status"] == "BROKEN"
    assert snapshot["raw_status"] == "done"
    assert snapshot["raw_verification_status"] == "verified"
    assert snapshot["raw_channel_status"] == "ok"
    assert snapshot["status_protocol_error"] == "STATE_STATUS_INVALID"
    assert snapshot["verification_protocol_error"] == "STATE_VERIFICATION_STATUS_INVALID"
    assert snapshot["channel_protocol_error"] == "STATE_CHANNEL_STATUS_INVALID"
    assert snapshot["can_closeout"] is False
    assert snapshot["recovery_decision"]["action"] == "manual_review"


def test_run_state_snapshot_projects_approval_wait_to_waiting_for_user():
    from agent_py_agent.agent.contracts.state_machine import run_state_snapshot_from_task

    task = SimpleNamespace(
        id="run-5",
        status="BLOCKED",
        verification_status="UNVERIFIED",
        channel_status="OK",
        failure_type="APPROVAL_REQUIRED",
        has_progress=True,
    )

    snapshot = run_state_snapshot_from_task(task)

    assert snapshot["lifecycle_phase"] == "WAITING_FOR_USER"
    assert snapshot["waiting_reason"] == "approval"
    assert snapshot["terminal_outcome"] == "blocked"
    assert snapshot["recovery_decision"]["action"] == "request_approval"
    assert snapshot["recovery_decision"]["secondary_action"] == "stop"


def test_run_state_snapshot_projects_waiting_for_tool_to_tool_wait_reason():
    from agent_py_agent.agent.contracts.state_machine import run_state_snapshot_from_task

    task = SimpleNamespace(
        id="run-6",
        status="WAITING_FOR_TOOL",
        verification_status="UNVERIFIED",
        channel_status="OK",
        has_progress=True,
    )

    snapshot = run_state_snapshot_from_task(task)

    assert snapshot["lifecycle_phase"] == "WAITING_FOR_TOOL"
    assert snapshot["waiting_reason"] == "tool"
    assert snapshot["terminal_outcome"] == "active"


def test_run_state_snapshot_projects_timeout_to_timeout_terminal_outcome():
    from agent_py_agent.agent.contracts.state_machine import run_state_snapshot_from_task

    task = SimpleNamespace(
        id="run-7",
        status="TIMEOUT",
        verification_status="UNVERIFIED",
        channel_status="OK",
        runner_last_error="tool timed out after 240 seconds",
        has_progress=False,
    )

    snapshot = run_state_snapshot_from_task(task)

    assert snapshot["lifecycle_phase"] == "BLOCKED"
    assert snapshot["waiting_reason"] == "none"
    assert snapshot["terminal_outcome"] == "timed_out"
    assert snapshot["recovery_decision"]["action"] == "repair"
    assert snapshot["failure_type"] == "UNKNOWN_ERROR"


def test_taken_over_source_cannot_be_repaired_or_replaced_again():
    from agent_py_agent.agent.contracts.state_machine import run_state_snapshot_from_task

    snapshot = run_state_snapshot_from_task(SimpleNamespace(
        id="run-taken-over",
        status="TAKEN_OVER",
        channel_status="BROKEN",
        failure_type="APPROVAL_REQUIRED",
    ))

    assert snapshot["status"] == "TAKEN_OVER"
    assert snapshot["status_protocol_error"] == ""
    assert snapshot["lifecycle_phase"] == "TAKEN_OVER"
    assert snapshot["terminal_outcome"] == "cancelled"
    assert snapshot["waiting_reason"] == "none"
    assert not snapshot["can_dispatch"]
    assert not snapshot["can_repair"]
    assert snapshot["recovery_decision"] == {
        "action": "stop", "reason": "taken_over", "allow_new_run": False, "secondary_action": "",
    }


def test_run_state_snapshot_does_not_classify_free_text_runner_error():
    from agent_py_agent.agent.contracts.state_machine import run_state_snapshot_from_task

    task = SimpleNamespace(
        id="run-text-error",
        status="FAILED",
        verification_status="UNVERIFIED",
        channel_status="OK",
        runner_last_error="tool timed out after 240 seconds",
        has_progress=True,
    )

    snapshot = run_state_snapshot_from_task(task)

    assert snapshot["failure_type"] == "UNKNOWN_ERROR"
    assert snapshot["recovery_decision"]["action"] == "repair"
