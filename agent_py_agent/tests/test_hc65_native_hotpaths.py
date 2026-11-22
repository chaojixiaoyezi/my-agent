from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core import tool_model_generation as generation
from agent_py_agent.agent.agent_core._runtime_params import ToolLoopExecuteParams
from agent_py_agent.agent.agent_core.model.response_provenance import response_provenance_error
from agent_py_agent.agent.agent_core.tool_loop.model_turn import (
    ModelTurnRequest,
    sample_and_accept_model_response,
)
from agent_py_agent.agent.backends.base import EchoBackend
from agent_py_agent.agent.backends.provider_backoff import provider_retry_scope
from agent_py_agent.agent.capability import runtime_config_reload
from agent_py_agent.agent.capability.config import CapabilityConfig
from agent_py_agent.tests._tool_runtime_harness import make_test_protocol_snapshot


def test_tool_input_progress_uses_live_config_and_preserves_sink_order(monkeypatch):
    delivered = []
    config = CapabilityConfig(
        subagent_stream_activity_projection_enabled=False,
        subagent_stream_activity_interval_seconds=30,
    )
    agent = SimpleNamespace(_capability_config_runtime_snapshot=SimpleNamespace(config=config))
    params = SimpleNamespace(
        live_archive_state={"_current_model_turn_id": "turn-1"},
        effective_on_chunk=SimpleNamespace(
            write_tool_input_progress=lambda payload: delivered.append(("sink", payload)),
        ),
    )
    state = generation._ModelGenerationState(
        agent=agent,
        params=params,
        chunk_filter=None,
        ledger=None,
        call_id="call-1",
        tool_rounds=2,
        first_token_timeout_seconds=0,
        on_chunk=None,
        retry_sink=None,
        tools=[],
    )
    backend = SimpleNamespace(supports_tool_input_progress=True)
    def trace(event):
        delivered.append(("trace", event))

    monkeypatch.setattr(generation, "trace_runner_model_stream_active", trace)
    times = iter((100.0, 115.0, 130.0))
    monkeypatch.setattr(generation.time, "monotonic", lambda: next(times))

    callback = generation._tool_input_progress_callback(backend, state)
    disabled = {"received_chars": 4}
    callback(disabled)
    assert delivered == [("sink", disabled)]

    # 回调已经交给供应商，启用开关后下一块仍读取实时配置。
    updated_config = CapabilityConfig(subagent_stream_activity_interval_seconds=30)
    monkeypatch.setattr(runtime_config_reload, "capability_config_for_agent", lambda owner: updated_config)
    started = {"received_chars": 10}
    throttled = {"received_chars": 11}
    elapsed = {"received_chars": 12}
    for payload in (started, throttled, elapsed):
        callback(payload)

    assert [kind for kind, _ in delivered] == ["sink", "trace", "sink", "sink", "trace", "sink"]
    assert delivered[2][1] is started
    assert delivered[3][1] is throttled
    assert delivered[5][1] is elapsed
    first, last = delivered[1][1], delivered[4][1]
    assert first.agent is last.agent is agent
    assert first.params is last.params is params
    assert first.tool_rounds == last.tool_rounds == 2
    assert first.stream_kind == last.stream_kind == "tool_input"
    assert (first.observed_chars, last.observed_chars) == (2, 6)

    backend.supports_tool_input_progress = False
    assert generation._tool_input_progress_callback(backend, state) is None


def test_managed_provider_episode_stamps_and_closes_one_logical_model_turn(monkeypatch):
    agent = SimpleNamespace(backend=EchoBackend(), config=SimpleNamespace(request_timeout=5))
    params = ToolLoopExecuteParams(
        user_prompt="hello",
        memories=[],
        runtime_injections=[],
        prompt_files=[],
        tool_catalog_section="",
        tool_recommendations_section="",
        tool_context=[],
        effective_on_chunk=None,
        allowed_tools=None,
        write_boundary=None,
        task_attributes=None,
        request_id="request-1",
        run_id="run-1",
        task_id="task-1",
        attempt_id="attempt-1",
        one_shot_tool_calls=set(),
        executed_tools=[],
        archive_tool_calls=[],
        tool_protocol_snapshot=make_test_protocol_snapshot(source_protocol="text"),
    )
    ledger = generation.model_call_ledger(agent)
    close = ledger.close_logical_call
    identity = "previously-persisted-episode"
    events = []

    def observed_close(**kwargs):
        events.append(("close", kwargs["logical_call_id"]))
        close(**kwargs)

    monkeypatch.setattr(ledger, "close_logical_call", observed_close)

    def sample():
        request = generation.ModelGenerateParams(agent, params, "hello", 0)
        return ModelTurnRequest("hello", generation.generate_model_response(request), params)

    def accounted(observed_params, response):
        assert observed_params is params
        assert not response_provenance_error(params, response)
        assert response.response_provenance.logical_call_id == identity
        events.append(("account", ledger.record(response.response_provenance.call_id).metadata["logical_call_id"]))

    def run_with_ack(accepted):
        def acknowledge(episode_id, episode_generation):
            assert (episode_id, episode_generation) == (identity, 7)
            events.append(("ack", episode_id))
            return accepted

        with provider_retry_scope(
            slot_release=True, resumed=True, logical_call_id=identity, episode_generation=7,
            acknowledge_episode=acknowledge,
        ) as scope:
            turn = sample_and_accept_model_response(
                sample,
                retry_allowed=lambda: True,
                account_response=accounted,
                restore_rejected_input=lambda *_: pytest.fail("echo response unexpectedly rejected"),
                acknowledge_input=lambda *_: events.append(("input", identity)),
            )
            assert scope.logical_call_id == ""
            return turn

    with pytest.raises(InterruptedError, match="恢复期确认未获当前执行资格"):
        run_with_ack(False)
    assert events == [("account", identity), ("ack", identity)]

    turn = run_with_ack(True)
    assert events[-4:] == [
        ("account", identity), ("ack", identity), ("close", identity), ("input", identity),
    ]
    assert turn.response.response_provenance.logical_call_id == identity
    summary = ledger.cumulative_summary(request_id=params.request_id)
    assert summary["logical_model_turn_count"] == 1
    assert summary["physical_model_attempt_count"] == 2
