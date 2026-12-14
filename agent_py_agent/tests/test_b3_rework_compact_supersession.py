"""真实工具回合和适配器载荷上的 Compact 让位回归。"""

from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from dataclasses import replace
from threading import Event
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends import http
from agent_py_agent.agent.backends.anthropic import AnthropicCompatibleBackend
from agent_py_agent.agent.backends.base import (
    BackendOptions,
    ProviderToolCapability,
    native_request_wire_view,
)
from agent_py_agent.agent.conversation import compact_request_budget
from agent_py_agent.agent.conversation.compact_checkpoint import committed_compact_checkpoint_chain
from agent_py_agent.agent.conversation.tool_discovery import (
    _wire_tools_removed_in_order,
    record_session_discovered_tools,
)
from agent_py_agent.agent.gateway_parts.request_context import (
    GatewayConversationLoadRequest,
    preflight_gateway_conversation,
)
from agent_py_agent.agent.tooling.models import ToolHandlerOutcome
from agent_py_agent.tests.test_active_turn_compact_projection import carried_case as carried_case
from agent_py_agent.tests.test_compactcall_websocket import _run_params
from agent_py_agent.tests.test_midturn_compact_prefix import _prepare_run
from agent_py_agent.tests.test_native_tool_ir_compact_and_orphan_sweep import _ContextCompactionSink
from agent_py_agent.tests.test_wave9_idle_compact_and_threshold_policy import (
    summary_case as summary_case,
)

_SUMMARY = (
    "[compact-live-handoff.v2]\n"
    "user_requirements: 核对材料\nkey_files: none\nverified_results: 源文件已读取\n"
    "errors_and_side_effects: 无\npending_user_requests: none\ncurrent_work: 已读取\nnext_step: 汇报"
)


def _backend():
    return AnthropicCompatibleBackend(BackendOptions(
        api_base="https://anthropic.example.test", api_key="synthetic", model_name="fixture",
        context_window_tokens=262_144, max_tokens=8_192, stream_enabled=False, prompt_cache_enabled=True,
    ))


@pytest.mark.parametrize("mutation", ["user_activity", "discovery_during_summary", "discovery_at_cas", "live_catalog_after_commit"])
def test_running_native_turn_uses_same_summary_with_fresh_exposure(tmp_path, monkeypatch, mutation):
    agent, thread, prior = _prepare_run(tmp_path, False)
    agent.backend = _backend()
    agent.config.memory_compact_trigger_percent = 55
    probe = None
    if mutation == "live_catalog_after_commit":
        from agent_py_agent.tests.test_b3_rework_provider_capability import _Provider

        probe = _Provider()
    else:
        agent.backend.probe_tool_capability = lambda: ProviderToolCapability(
            provider=agent.backend.name, endpoint="https://anthropic.example.test", model="fixture",
            stream=False, native_supported=True, evidence="fake_transport",
        )
    store = agent.conversation_store
    deferred = next(spec.category for spec in agent.tools.specs() if spec.name == "write_file")
    agent.tools.catalog_deferred_categories = [deferred]
    attributes = SimpleNamespace(task_attributes={"conversation_thread_id": thread.thread_id})
    record_session_discovered_tools(agent, ("read_file",), params=attributes)
    thread = store.threads.require(thread.thread_id)
    entered, release = Event(), Event()
    business, summaries, executed, exposures = [], [], [], []
    # 同一个后端可同时处理预先摘要和前台工具请求；只能给本次辅助调用的运输打标。
    summary_running = ContextVar("b3_summary_running", default=False)
    generate = compact_request_budget.generate_auxiliary_model_response

    def summarize(request):
        marker = summary_running.set(True)
        try:
            return generate(request)
        finally:
            summary_running.reset(marker)

    def send(request):
        if probe is not None and [tool["name"] for tool in request.payload.get("tools", ())] == ["my_agent_capability_probe"]:
            status, response = probe.reply("/messages", request.payload)
            assert status == 200
            return response
        if summary_running.get():
            summaries.append(request.payload)
            entered.set()
            assert release.wait(10)
            return {"stop_reason": "end_turn", "content": [{"type": "text", "text": _SUMMARY}]}
        generation = store.threads.require(thread.thread_id).compact_generation
        business.append((generation, request.payload))
        post_compact = sum(current > 0 for current, _payload in business)
        if generation == 0 or (mutation == "live_catalog_after_commit" and post_compact == 1):
            assert len(business) <= 8
            return {"stop_reason": "tool_use", "content": [{
                "type": "tool_use", "id": f"read-{len(business)}", "name": "read_file", "input": {"path": "fixture.txt"},
            }]}
        return {"stop_reason": "end_turn", "content": [{"type": "text", "text": "完成"}]}

    def read(_params):
        executed.append(True)
        output = ("补充内容" if store.threads.require(thread.thread_id).compact_generation
                  else "细节合成行。" * 10_000)
        return ToolHandlerOutcome(tool="read_file", ok=True, output=output)

    def discover():
        record_session_discovered_tools(agent, ("write_file",), params=attributes)
        exposures.append(store.threads.require(thread.thread_id).loaded_tool_names)

    class Sink(_ContextCompactionSink):
        def write_conversation_compact_progress(self, value):
            if mutation == "discovery_at_cas" and value["stage"] == "committing" and not exposures:
                discover()
            if mutation == "live_catalog_after_commit" and value["phase"] == "completed":
                assert agent.config.tool_catalog_mode == "compact"
                agent.config.tool_catalog_mode = "full"
            return super().write_conversation_compact_progress(value)

    sink = Sink()
    monkeypatch.setattr(compact_request_budget, "generate_auxiliary_model_response", summarize)
    monkeypatch.setattr(http, "post_json", send)
    monkeypatch.setattr(agent.tools.tools["read_file"], "execute", read)
    params = replace(_run_params(agent, thread, prior, []), on_chunk=sink)
    if mutation == "live_catalog_after_commit":
        release.set()
        completed = agent.run("本轮要求", params=params)
    else:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(agent.run, "本轮要求", params=params)
            try:
                if not entered.wait(30):
                    pytest.fail(f"摘要请求未抵达：{future.result(timeout=1)}")
                if mutation == "discovery_during_summary":
                    discover()
                result = preflight_gateway_conversation(GatewayConversationLoadRequest(
                    agent, {"conversation": {"thread_id": thread.thread_id}}, "next-request", "等当前轮结束继续",
                ))
                assert result.thread_id == thread.thread_id and not result.load_errors
                assert store.threads.require(thread.thread_id).metadata["last_user_activity_request_id"] == "next-request"
            finally:
                release.set()
            completed = future.result(30)
    assert completed.response == "完成", ([(gen, len(w.get("tools", ()))) for gen, w in business], sink.progress_rows)
    assert len(summaries) == 1 and executed
    assert business[-1][0] == 1
    if mutation == "live_catalog_after_commit":
        assert probe.probes == ["native", "shallow", "off_list"]
        resumed, next_logical = [wire for generation, wire in business if generation == 1]
        assert any("嵌套约束请用" in tool["description"] for tool in resumed["tools"])
        assert all("嵌套约束请用" not in tool["description"] for tool in next_logical["tools"])
    assert ("write_file" in {tool["name"] for tool in business[-1][1]["tools"]}) == bool(exposures)
    assert sum(row["stage"] == "committing" for row in sink.progress_rows) == 1 + (mutation == "discovery_at_cas")
    assert sink.progress_rows[-1]["phase"] == "completed"
    assert all(row["phase"] != "failed" for row in sink.progress_rows)
    current = store.threads.require(thread.thread_id)
    assert current.compact_generation == 1 and current.compact_consecutive_failures == 0
    if mutation != "live_catalog_after_commit":
        assert current.metadata["last_user_activity_request_id"] == "next-request"
    checkpoint, = committed_compact_checkpoint_chain(agent, current)
    assert checkpoint["source_tool_call_ids"]
    assert not any(item.get("name") == "write_file" for _generation, payload in business for message in payload["messages"]
                   for item in message.get("content", ()) if isinstance(item, dict) and item.get("type") == "tool_use")


def test_anthropic_final_cold_eviction_preserves_fixed_and_payload_bytes():
    backend = _backend()

    def project(*names):
        return native_request_wire_view(backend, "继续", tools=[
            {"name": name, "description": "说明", "input_schema": {"type": "object", "properties": {}}}
            for name in names
        ], tool_choice=None, messages=[], request_options=None)

    baseline = project("fixed1", "fixed2", "cold")
    candidate = project("fixed1", "fixed2")
    assert baseline.tools[-1]["cache_control"] == candidate.tools[-1]["cache_control"] == {"type": "ephemeral"}
    assert _wire_tools_removed_in_order(baseline, candidate, {"cold"})

    def change(index, descriptor):
        tools = list(candidate.tools)
        tools[index] = descriptor
        return replace(candidate, tools=tuple(tools), payload={**candidate.payload, "tools": tools})

    earlier, last = candidate.tools
    assert not _wire_tools_removed_in_order(baseline, change(0, dict(reversed(tuple(earlier.items())))), {"cold"})
    assert not _wire_tools_removed_in_order(baseline, change(0, {**earlier, "cache_control": last["cache_control"]}), {"cold"})
    assert not _wire_tools_removed_in_order(baseline, change(1, {**last, "description": "变化"}), {"cold"})
    assert not _wire_tools_removed_in_order(baseline, change(1, {**last, "cache_control": {"type": "ephemeral", "ttl": "1h"}}), {"cold"})


@pytest.mark.parametrize("mutation", ["tool_surface", "user_activity"])
def test_idle_cas_abort_discards_candidate_and_keeps_approval_cursor(summary_case, monkeypatch, mutation):
    from agent_py_agent.agent.conversation.compact_projection import ConversationCompactProjection
    from agent_py_agent.agent.gateway_parts import compact_operations as idle

    agent, store, row = summary_case
    cursor_key = (str(store.storage.root), str(agent.home_paths.owner_home_dir), row.thread_id)
    scan = {"phase": "roots", "ticks": 1}
    monkeypatch.setitem(idle._IDLE_APPROVAL_SCAN_CURSORS, cursor_key, scan)
    monkeypatch.setattr(idle, "idle_compact_busy_state", lambda *_: "")
    monkeypatch.setattr(agent.config, "memory_compact_idle_max_per_tick", 1)
    wire = native_request_wire_view(_backend(), "继续", tools=[
        {"name": "tool_search", "input_schema": {"type": "object"}},
    ], tool_choice=None, messages=[], request_options=None)
    phases, outcomes, attempts = [], [], []
    prepare = idle.prepare_conversation_context
    update = store.threads.update_compact_state
    maybe_compact = idle.maybe_auto_compact_idle_session

    def project(view):
        return ConversationCompactProjection(
            20_000 if view.is_candidate else 650_000, object(), wire_view=wire,
            wire_params=SimpleNamespace(), wire_scope_key="anthropic-fixture",
        )

    def prepare_with_wire(agent, store, thread, *, options):
        return prepare(agent, store, thread, options=replace(options, request_projector=project,
                                                             progress_callback=phases.append))

    def race(thread_id, **kwargs):
        attempts.append(kwargs["admitted_surface"])
        assert kwargs["expected_user_activity_generation"] == row.metadata["user_activity_generation"]
        if mutation == "tool_surface":
            store.threads.update_atomic(thread_id, lambda current: replace(
                current, metadata={**current.metadata, "pending_discovered_tools": ["read_file"]},
            ))
        else:
            store.threads.record_user_activity(thread_id, now=7400.0, request_id="second-user")
        return update(thread_id, **kwargs)

    def capture(*args, **kwargs):
        outcome = maybe_compact(*args, **kwargs)
        outcomes.append(outcome)
        return outcome

    monkeypatch.setattr(idle, "prepare_conversation_context", prepare_with_wire)
    monkeypatch.setattr(idle, "maybe_auto_compact_idle_session", capture)
    monkeypatch.setattr(store.threads, "update_compact_state", race)
    assert idle.idle_compact_maintenance_tick(agent, cursor={}, now=7400.0) == {
        "checked": 1, "compacted": 0, "failed": 0,
    }
    assert outcomes[0]["cas_aborted"] and outcomes[0]["aborted_by_concurrent_activity"]
    assert idle._IDLE_APPROVAL_SCAN_CURSORS[cursor_key] is scan
    assert len(attempts) == 1 and attempts[0] is not None
    assert (phases[-1]["phase"], phases[-1]["stage"]) == ("superseded", "candidate_discarded")
    latest = store.threads.require(row.thread_id)
    assert latest.compact_generation == 0 and latest.compact_consecutive_failures == 0
    assert latest.compacted_through_message_id == row.compacted_through_message_id


def _exact_tool_projection(names, *, tokens=100):
    from agent_py_agent.agent.conversation.compact_projection import ConversationCompactProjection

    wire = native_request_wire_view(_backend(), "续接", tools=[
        {"name": name, "input_schema": {"type": "object"}} for name in ("tool_search", *names)
    ], tool_choice=None, messages=[], request_options=None)
    return ConversationCompactProjection(tokens, object(), effective_loaded_tool_names_applied=True, wire_view=wire,
                                         wire_params=SimpleNamespace(), wire_scope_key="anthropic-fixture")


@pytest.mark.parametrize("races", [1, 2])
def test_active_turn_readmission_uses_same_summary_and_has_one_cas_retry(carried_case, races):
    from agent_py_agent.agent.conversation.compact_guard import CompactSurfaceSupersededError
    from agent_py_agent.tests.test_active_turn_compact_projection import _compact

    case = carried_case
    params = SimpleNamespace(task_attributes={"conversation_thread_id": case.thread.thread_id})
    projected, progress, changes = [], [], []

    def project(summary, _retained, _generation, *, active_loaded_tool_names=None):
        names = () if active_loaded_tool_names is None else active_loaded_tool_names
        projected.append((summary, names))
        return _exact_tool_projection(names)

    def stage(event):
        progress.append(event)
        if event["stage"] == "committing" and len(changes) < races:
            changes.append(f"discovered_{len(changes)}")
            record_session_discovered_tools(case.agent, (changes[-1],), params=params)

    if races == 2:
        with pytest.raises(CompactSurfaceSupersededError):
            _compact(case, progress_callback=stage, request_projector=project)
        assert (progress[-1]["phase"], progress[-1]["stage"]) == ("superseded", "candidate_discarded")
    else:
        result = _compact(case, progress_callback=stage, request_projector=project)
        assert result.compacted and result.admitted_surface.chosen_names == tuple(changes)
        assert result.request_projection.wire_view.tool_names == ("tool_search", *changes)
        assert progress[-1]["phase"] == "completed"
    assert len(case.summaries) == 1
    assert projected == [(projected[0][0], ()), (projected[0][0], (changes[0],))]
    assert sum(event["stage"] == "committing" for event in progress) == 2
    current = case.store.threads.require(case.thread.thread_id)
    assert current.compact_generation == 2 - races and current.compact_consecutive_failures == 0
    assert current.loaded_tool_names == tuple(changes)


def test_transcript_readmission_commits_remeasured_tools_with_original_source(summary_case):
    from agent_py_agent.agent.conversation.compact import (
        ConversationCompactOptions,
        prepare_conversation_context,
    )

    agent, store, row = summary_case
    params = SimpleNamespace(task_attributes={"conversation_thread_id": row.thread_id})
    original_generate = agent.backend.generate
    generated, events, projections = [], [], []

    def summarize(*args, **kwargs):
        generated.append(True)
        return original_generate(*args, **kwargs)

    def project(view):
        if not view.is_candidate:
            return _exact_tool_projection((), tokens=650_000)
        names = view.active_loaded_tool_names or ()
        projections.append((view.summary, names))
        return _exact_tool_projection(names, tokens=20_000)

    def stage(event):
        if event["stage"] == "committing" and not any(p["stage"] == "committing" for p in events):
            record_session_discovered_tools(agent, ("new_discovery",), params=params)
        events.append(event)

    agent.backend.generate = summarize
    result = prepare_conversation_context(agent, store, row, options=ConversationCompactOptions(
        force=True, request_projector=project, progress_callback=stage,
    ))
    assert result.compacted and result.thread.compact_generation == 1 and len(generated) == 1
    assert result.admitted_surface.chosen_names == ("new_discovery",)
    assert result.request_projection.wire_view.tool_names == ("tool_search", "new_discovery")
    assert projections[-1][1] == ("new_discovery",) and len({item[0] for item in projections}) == 1
    assert sum(event["stage"] == "committing" for event in events) == 2
    assert events[-1]["phase"] == "completed"
    checkpoint, = committed_compact_checkpoint_chain(agent, result.thread)
    assert checkpoint["source_message_ids"] and checkpoint["source_end_message_id"] == result.thread.compacted_through_message_id
