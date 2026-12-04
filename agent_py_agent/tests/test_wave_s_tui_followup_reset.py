"""定向验证迟到输入回执与会话重置的交错。"""

from queue import Full
from threading import Event, Lock
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts.execution_target import GatewayExecutionTarget
from agent_py_agent.agent.gateway_parts.request_client import GatewayAskExecutionOptions
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.cli.chat import _ChatJobQueue
from agent_py_agent.cli.chat_client_context import ActiveTurnInputDelivery, ActiveTurnInputResult
from agent_py_agent.cli.chat_parts.tui_actions import (
    _ensure_active_input_reconciler,
    _tui_enqueue_job,
)
from agent_py_agent.cli.chat_parts.tui_input_delivery import TuiActiveInputOutboxEntry
from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime


@pytest.fixture(params=[
    pytest.param((OwnerIdentity.local_main(), "request"), id="local-main"),
    pytest.param((OwnerIdentity.provider_user("feishu", "followup-owner"), "task"), id="feishu-scoped"),
])
def followup(request, tmp_path):
    owner, target_kind = request.param
    root = tmp_path / owner.provider / owner.owner_id
    runtime = TuiRuntime("followup-session")
    target = GatewayExecutionTarget("old-thread", target_kind, "old-turn", "old-claim").to_dict()
    runtime.publish_execution_target(target)
    runtime.enqueue_active_turn_input("input-id", "用户可见的补充")
    stopped = Event()
    stopped.set()
    options = GatewayAskExecutionOptions()

    def reject(session_id, *, message, message_id, expected_turn_id, expected_execution, execution_options):
        assert session_id == "followup-session"
        assert (message, message_id) == ("完整补充", "input-id")
        assert (expected_turn_id, expected_execution) == ("old-turn", target)
        assert execution_options == options
        return ActiveTurnInputResult(ActiveTurnInputDelivery.REJECTED)

    params = SimpleNamespace(
        tui_runtime=runtime,
        jobs=_ChatJobQueue(maxsize=1),
        state_lock=Lock(),
        is_running_ref=[True],
        pending_jobs_ref_for_enqueue=[0],
        paths=SimpleNamespace(root=root),
        current_session_id="followup-session",
        stop_event=stopped,
        agent=SimpleNamespace(request_active_turn_input=reject),
    )
    reconciler = _ensure_active_input_reconciler(params)
    reconciler.enqueue(TuiActiveInputOutboxEntry(
        "input-id", "old-turn", "完整补充", "用户可见的补充",
        execution_options=options,
        expected_execution=target,
    ))
    return params, reconciler, reconciler._read_entries()["input-id"]


@pytest.mark.parametrize("reset_before_receipt", [False, True])
def test_rejected_followup_queues_once_and_displays_after_reset(followup, reset_before_receipt):
    params, reconciler, entry = followup
    runtime = params.tui_runtime
    if reset_before_receipt:
        runtime.publish_conversation_reset("new-thread")

    reconciler._reconcile_one(entry)
    assert reconciler._read_entries() == {}
    assert runtime.store.snapshot().pending_steers == ()
    if not reset_before_receipt:
        runtime.publish_conversation_reset("new-thread")

    job = params.jobs.get_nowait()
    reconciler._reconcile_one(entry)
    assert params.jobs.empty()
    assert params.pending_jobs_ref_for_enqueue == [1]
    assert (job.user, job.display_text) == (entry.text, entry.display_text)
    assert runtime.execution_target() is None
    runtime.begin_turn(job.request_id)
    assert [
        block.text for block in runtime.store.snapshot().stable_blocks if block.role == "user"
    ] == [entry.display_text]


def test_full_queue_releases_rejected_followup_for_durable_retry(followup):
    params, reconciler, entry = followup
    runtime = params.tui_runtime
    assert _tui_enqueue_job(params, "已有任务", execution_options=entry.execution_options)
    runtime.publish_conversation_reset("new-thread")

    with pytest.raises(Full, match="CHAT_QUEUE_FULL"):
        reconciler.on_rejected(entry)
    reconciler._reconcile_one(entry)
    pending = reconciler._read_entries()[entry.message_id]
    assert pending.attempts == 1
    assert params.pending_jobs_ref_for_enqueue == [1]

    previous = params.jobs.get_nowait()
    runtime.begin_turn(previous.request_id)
    reconciler._reconcile_one(pending)
    assert reconciler._read_entries() == {}
    assert params.jobs.get_nowait().user == entry.text
    assert params.jobs.empty()


def test_reset_preserves_observed_prompt_without_making_it_editable():
    runtime = TuiRuntime("followup-session")
    runtime.enqueue_prompt("gateway-queued", "已由网关接纳", queued=True, observed=True)

    runtime.publish_conversation_reset("new-thread")
    assert not runtime.has_queued_prompt("gateway-queued")
    runtime.restore_prompts(("gateway-queued",))
    runtime.begin_turn("gateway-queued")
    assert [
        block.text for block in runtime.store.snapshot().stable_blocks if block.role == "user"
    ] == ["已由网关接纳"]
