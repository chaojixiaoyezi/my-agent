from types import SimpleNamespace

from agent_py_agent.agent.agent_core import tool_model_generation as generation
from agent_py_agent.agent.capability import runtime_config_reload
from agent_py_agent.agent.capability.config import CapabilityConfig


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
