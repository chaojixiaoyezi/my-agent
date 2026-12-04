"""H1-01：插话写盘或展示回调阻塞时，模型等待方仍可返回。"""
from __future__ import annotations

from dataclasses import replace
from queue import Queue
from threading import Event, Thread

import pytest

from agent_py_agent.agent.agent_core.runtime.guidance import acknowledge_injected_turn_input
from agent_py_agent.agent.agent_core.tool_model_generation import (
    generate_model_response,
    generate_model_response_steps,
)
from agent_py_agent.agent.backends.errors import ProviderTimeoutError
from agent_py_agent.agent.concurrency.interrupt import (
    InterruptHandle,
    continuation_interrupt_scope,
)
from agent_py_agent.agent.conversation import store_guidance_submission
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.request_binding import GatewayActiveTurnTransition
from agent_py_agent.tests.test_abandoned_call_steer_race import _AcceptBackend
from agent_py_agent.tests.test_steer_delivery_recovery import _batches, _generation_request, _steer


class _ReplySink:
    def __init__(self) -> None:
        self.submissions = []

    def __call__(self, _text) -> None:
        pass

    def submit_active_turn_input(self, message_ids, *, provider_call_id, client_messages) -> None:
        self.submissions.append((message_ids, provider_call_id, client_messages))


@pytest.mark.parametrize(
    "owner_id", ["local/main", "providers/feishu/users/ou_wave_q"], ids=["tui", "feishu"],
)
@pytest.mark.parametrize(
    ("blocked_stage", "guard_outcome"),
    [("write", "stop"), ("write", "timeout"), ("display", "stop")],
    ids=["write-stop", "write-timeout", "display-stop"],
)
def test_slow_guidance_submission_does_not_hold_model_guard(
    tmp_path, monkeypatch, owner_id, blocked_stage, guard_outcome,
):
    owner_root = tmp_path / owner_id
    turn_id = "req-steer"
    attempt_id = "attempt-1"
    dedupe_key = "steer-a"
    request_path = owner_root / "gateway" / "requests" / "processing" / f"{turn_id}.json"
    request_path.parent.mkdir(parents=True)
    write_json_file_atomic(request_path, {
        "id": turn_id, "status": "processing", "turn_phase": "open",
        "execution_attempt_id": attempt_id, "owner_id": owner_id,
    })
    store = ConversationStore(owner_root / "conversations")
    entry = _steer(store, turn_id, dedupe_key)
    backend = _AcceptBackend()
    request = _generation_request(store, backend, entry, timeout=60.0)
    sink = _ReplySink()
    request = replace(request, params=replace(
        request.params,
        effective_on_chunk=sink,
        active_turn_transition_callback=GatewayActiveTurnTransition(request_path, turn_id, attempt_id),
    ))

    stage_entered, stage_release, poll_guard = Event(), Event(), Event()
    interrupt = InterruptHandle()
    parked_calls = Queue()
    outcomes = Queue()
    def hold_first_stage():
        if not stage_entered.is_set():
            stage_entered.set()
            assert stage_release.wait(20), "测试未放行插话提交"

    if blocked_stage == "write":
        actual_write = store_guidance_submission.write_json_file_atomic

        def slow_batch_write(path, payload, **kwargs):
            if payload.get("status") == "submitted":
                hold_first_stage()
            return actual_write(path, payload, **kwargs)

        monkeypatch.setattr(store_guidance_submission, "write_json_file_atomic", slow_batch_write)
    else:
        actual_display = sink.submit_active_turn_input

        def slow_display(*args, **kwargs):
            actual_display(*args, **kwargs)
            hold_first_stage()

        monkeypatch.setattr(sink, "submit_active_turn_input", slow_display)

    def wait_for_model():
        with continuation_interrupt_scope(interrupt):
            steps = generate_model_response_steps(request)
            try:
                parked = next(steps)
                parked_calls.put(parked)
                parked.start()
                assert poll_guard.wait(15), "测试未驱动等待守卫"
                if guard_outcome == "timeout":
                    # 写入确定已停住后再驱动到期分支，避免依赖线程启动速度。
                    parked.deadline = 0.0
                result = parked.try_result()
                assert result is not None and result.guard_outcome == guard_outcome
                steps.send(result)
            except BaseException as exc:
                outcomes.put(exc)
            finally:
                steps.close()

    waiter = Thread(target=wait_for_model, daemon=True)
    waiter.start()
    parked = None
    try:
        parked = parked_calls.get(timeout=5)
        assert stage_entered.wait(5), f"模型工作项未抵达插话提交阶段 {blocked_stage}"
        if blocked_stage == "display":
            assert _batches(store, turn_id) == [(parked.model_call_id, "submitted", [entry.guidance_id])]
        if guard_outcome == "stop":
            interrupt.cancel()
        poll_guard.set()
        outcome = outcomes.get(timeout=5)
        if guard_outcome == "stop":
            assert isinstance(outcome, InterruptedError), repr(outcome)
        else:
            assert isinstance(outcome, ProviderTimeoutError), repr(outcome)
            assert outcome.stage == "wall_clock"
        assert not parked.exited(), "守卫应在插话提交阶段仍阻塞时返回"
    finally:
        stage_release.set()
        poll_guard.set()
        waiter.join(timeout=5)
        if parked is not None:
            assert parked.worker.join(timeout=5), "原模型工作项未完成收尾"

    assert not waiter.is_alive()
    assert backend.calls == 0
    published = []
    if blocked_stage == "display":
        published.append(((dedupe_key,), parked.model_call_id, ((dedupe_key, entry.message),)))
    assert sink.submissions == published
    receipt = store.guidance.receipt(dedupe_key)
    assert (receipt.status, receipt.attempt_id, receipt.submission_id, receipt.submitted_at) == (
        "reserved", attempt_id, "", 0.0,
    )
    assert _batches(store, turn_id) == [(parked.model_call_id, "rejected", [entry.guidance_id])]

    assert generate_model_response(request).text == "accepted"
    receipt = store.guidance.receipt(dedupe_key)
    assert receipt.status == "submitted" and receipt.submission_id != parked.model_call_id
    assert _batches(store, turn_id) == [
        (parked.model_call_id, "rejected", [entry.guidance_id]),
        (receipt.submission_id, "submitted", [entry.guidance_id]),
    ]
    assert sink.submissions == [
        *published,
        ((dedupe_key,), receipt.submission_id, ((dedupe_key, entry.message),)),
    ]
    assert backend.calls == 1
    assert acknowledge_injected_turn_input(request.agent, request.params) == 1
    assert store.guidance.receipt(dedupe_key).status == "consumed"
