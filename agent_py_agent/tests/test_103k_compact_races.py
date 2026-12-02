from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends.base import ModelResponse
from agent_py_agent.agent.common.cancellation import ToolCancelled
from agent_py_agent.agent.conversation import compact_request_budget
from agent_py_agent.agent.conversation.compact import (
    ConversationCompactOptions,
    prepare_conversation_context,
)
from agent_py_agent.agent.conversation.compact_projection import ConversationCompactProjection
from agent_py_agent.agent.conversation.compact_provider_surface import (
    ConversationCompactProviderSurface,
)
from agent_py_agent.agent.conversation.compact_tool_admission import (
    CompactToolStateConflictError,
    assert_compact_tool_state,
    freeze_compact_tool_state,
    plan_compact_tool_headroom,
)
from agent_py_agent.agent.conversation.models import ConversationCompactCommit
from agent_py_agent.agent.conversation.tool_discovery import (
    PENDING_DISCOVERED_TOOLS_KEY,
    record_session_discovered_tools,
    runtime_tool_surface_fingerprint,
)
from agent_py_agent.agent.tooling.models import ToolModelHints, ToolModelSpec
from agent_py_agent.tests.test_103k_compact_valve import _search_capable_registry
from agent_py_agent.tests.test_active_turn_compact_projection import _compact as _active_compact
from agent_py_agent.tests.test_active_turn_compact_projection import carried_case  # noqa: F401
from agent_py_agent.tests.test_b2w2b_s208_compact_admission import _agent_and_thread


def _append_messages(store, thread_id: str, count: int = 8) -> None:
    for idx in range(count):
        store.messages.append({
            "thread_id": thread_id,
            "role": "user" if idx % 2 == 0 else "assistant",
            "content": f"msg-{idx} " + ("w " * 800),
            "message_id": f"m-{idx}-{store.threads.load(thread_id).compact_generation}",
        })


def test_concurrent_new_tool_forces_replan_without_loss(tmp_path, monkeypatch):
    agent, store, thread, _snap, _specs = _agent_and_thread(
        tmp_path, ("keep",), {"keep": 200, "concurrent_native": 200}, pins=("keep",),
    )
    _append_messages(store, thread.thread_id)
    params = SimpleNamespace(task_attributes={"conversation_thread_id": thread.thread_id})
    llm_calls = 0

    def summarize(_req):
        nonlocal llm_calls
        llm_calls += 1
        assert record_session_discovered_tools(agent, ("concurrent_native",), params=params, native=True)
        return ModelResponse(text="关键摘要。", backend="fake")

    monkeypatch.setattr(compact_request_budget, "generate_auxiliary_model_response", summarize)
    res = prepare_conversation_context(
        agent,
        store,
        store.threads.load(thread.thread_id),
        options=ConversationCompactOptions(
            force=True,
            provider_surface=ConversationCompactProviderSurface("prefix", None, "sys"),
        ),
    )
    assert res.compacted
    assert llm_calls == 1
    assert res.thread.loaded_tool_names == ("keep", "concurrent_native")


def test_same_name_rediscovery_and_new_pin_invalidate_plan(tmp_path, monkeypatch):
    agent, store, thread, _snap, _specs = _agent_and_thread(
        tmp_path, ("t1", "t2"), {"t1": 200, "t2": 200},
    )
    fp = runtime_tool_surface_fingerprint(agent, thread=thread)
    frozen_state = freeze_compact_tool_state(thread, runtime_surface_fingerprint=fp)
    params = SimpleNamespace(task_attributes={"conversation_thread_id": thread.thread_id})

    # Same-name rediscovery of already-loaded tool t1 invalidates CAS tool state.
    assert record_session_discovered_tools(agent, ("t1",), params=params, native=False)
    after_rediscovery = store.threads.load(thread.thread_id)
    with pytest.raises(CompactToolStateConflictError) as redisc_err:
        assert_compact_tool_state(after_rediscovery, frozen_state, current_runtime_surface_fingerprint=fp)
    assert redisc_err.value.reason == "rediscovered_relevant_tool"
    assert redisc_err.value.code == "COMPACT_SOURCE_CHANGED"

    # Concurrent new pin also invalidates plan under CAS.
    frozen_state_2 = freeze_compact_tool_state(after_rediscovery, runtime_surface_fingerprint=fp)
    after_pin = store.threads.update_atomic(
        thread.thread_id,
        lambda t: replace(t, metadata={**t.metadata, "pinned_tool_names": ["t2"]}),
    )
    with pytest.raises(CompactToolStateConflictError) as pin_err:
        assert_compact_tool_state(after_pin, frozen_state_2, current_runtime_surface_fingerprint=fp)
    assert pin_err.value.reason == "pinned_tools_changed"

    # End-to-end transcript compact replans on concurrent pin without second LLM call and preserves pinned tool.
    specs = [
        ToolModelSpec("t1", "t1", {"type": "object", "properties": {}},
                      hints=ToolModelHints(category="deferred", default_deferred=True, deferred_summary="t1")),
        ToolModelSpec("t2", "t2", {"type": "object", "properties": {}},
                      hints=ToolModelHints(category="deferred", default_deferred=True, deferred_summary="t2")),
    ]
    reg, snap, _ = _search_capable_registry(specs)
    agent.tools = reg
    agent._tool_runtime_snapshot = lambda: snap
    _append_messages(store, thread.thread_id)
    llm_calls = 0

    def summarize_then_pin(_req):
        nonlocal llm_calls
        llm_calls += 1
        store.threads.update_atomic(
            thread.thread_id,
            lambda t: replace(t, metadata={**t.metadata, "pinned_tool_names": ["t2"]}),
        )
        return ModelResponse(text="关键摘要。", backend="fake")

    monkeypatch.setattr(compact_request_budget, "generate_auxiliary_model_response", summarize_then_pin)
    res = prepare_conversation_context(
        agent,
        store,
        store.threads.load(thread.thread_id),
        options=ConversationCompactOptions(
            force=True,
            request_projector=lambda view: ConversationCompactProjection(
                200_000 if (not view.is_candidate or (view.active_loaded_tool_names is not None and "t1" in view.active_loaded_tool_names))
                else 20_000,
                object(),
                effective_loaded_tool_names_applied=view.active_loaded_tool_names is not None,
                admitted_loaded_tool_names=view.active_loaded_tool_names,
            ) if False else ConversationCompactProjection(
                100_000 if not view.is_candidate else (
                    180_000 if "t2" in (view.active_loaded_tool_names or after_pin.loaded_tool_names) and "t1" in (view.active_loaded_tool_names or after_pin.loaded_tool_names)
                    else 20_000
                ),
                object(),
                effective_loaded_tool_names_applied=view.active_loaded_tool_names is not None,
                admitted_loaded_tool_names=view.active_loaded_tool_names,
            ),
            provider_surface=ConversationCompactProviderSurface("prefix", None, "sys"),
        ),
    )
    assert res.compacted and llm_calls == 1
    assert "t2" in res.thread.loaded_tool_names


def test_pending_only_discovery_survives_healthy_compact(tmp_path, monkeypatch):
    agent, store, thread, _snap, _specs = _agent_and_thread(
        tmp_path, ("keep",), {"keep": 200, "brand_new_pending": 200}, pins=("keep",),
    )
    _append_messages(store, thread.thread_id)
    params = SimpleNamespace(task_attributes={"conversation_thread_id": thread.thread_id})

    def summarize(_req):
        assert record_session_discovered_tools(agent, ("brand_new_pending",), params=params, native=False)
        return ModelResponse(text="关键摘要。", backend="fake")

    monkeypatch.setattr(compact_request_budget, "generate_auxiliary_model_response", summarize)
    res = prepare_conversation_context(
        agent,
        store,
        store.threads.load(thread.thread_id),
        options=ConversationCompactOptions(
            force=True,
            provider_surface=ConversationCompactProviderSurface("prefix", None, "sys"),
        ),
    )
    assert res.compacted and res.thread.compact_generation == 1
    assert res.thread.loaded_tool_names == ("keep",)
    assert res.thread.metadata[PENDING_DISCOVERED_TOOLS_KEY] == ["brand_new_pending"]
    assert "brand_new_pending" in res.thread.metadata["discovered_tool_history"]


def test_schema_snapshot_change_invalidates_stale_plan(tmp_path):
    agent, store, thread, _snap, _specs = _agent_and_thread(
        tmp_path, ("keep",), {"keep": 200},
    )
    fp1 = runtime_tool_surface_fingerprint(agent, thread=thread)
    state = freeze_compact_tool_state(thread, runtime_surface_fingerprint=fp1)

    # Simulate schema/catalog change on agent runtime before commit
    agent.tools.surface_revision = 2
    fp2 = runtime_tool_surface_fingerprint(agent, thread=thread)
    assert fp2 != fp1
    with pytest.raises(CompactToolStateConflictError) as caught:
        assert_compact_tool_state(thread, state, current_runtime_surface_fingerprint=fp2)
    assert caught.value.reason == "runtime_surface_changed"

    with pytest.raises(CompactToolStateConflictError):
        store.threads.update_compact_state(
            thread.thread_id,
            commit=ConversationCompactCommit(
                summary="s", operation_evidence={}, checkpoint_id="c1",
                compacted_through_message_id="", compacted_through_byte_offset=0,
                source_messages=1, source_tool_pairs=0, publish_thread_view=True,
            ),
            expected_generation=thread.compact_generation,
            active_loaded_tool_names=("keep",),
            expected_tool_state=state,
            current_runtime_surface_fingerprint=fp2,
        )
    assert store.threads.load(thread.thread_id).compact_generation == 0


def test_cas_failure_does_not_publish_table_or_checkpoint(tmp_path):
    agent, store, thread, _snap, _specs = _agent_and_thread(
        tmp_path, ("a", "b"), {"a": 200, "b": 200},
    )
    fp = runtime_tool_surface_fingerprint(agent, thread=thread)
    stale_state = freeze_compact_tool_state(thread, runtime_surface_fingerprint=fp)

    winner = store.threads.update_compact_state(
        thread.thread_id,
        commit=ConversationCompactCommit(
            summary="winner summary", operation_evidence={}, checkpoint_id="ckpt-winner",
            compacted_through_message_id="", compacted_through_byte_offset=0,
            source_messages=1, source_tool_pairs=0, publish_thread_view=True,
        ),
        expected_generation=0,
        active_loaded_tool_names=("a",),
        expected_tool_state=stale_state,
        current_runtime_surface_fingerprint=fp,
    )
    assert winner.compact_generation == 1 and winner.compact_checkpoint_id == "ckpt-winner"

    with pytest.raises(RuntimeError):
        store.threads.update_compact_state(
            thread.thread_id,
            commit=ConversationCompactCommit(
                summary="loser summary", operation_evidence={}, checkpoint_id="ckpt-loser",
                compacted_through_message_id="", compacted_through_byte_offset=0,
                source_messages=1, source_tool_pairs=0, publish_thread_view=True,
            ),
            expected_generation=0,
            active_loaded_tool_names=("b",),
            expected_tool_state=stale_state,
            current_runtime_surface_fingerprint=fp,
        )
    latest = store.threads.load(thread.thread_id)
    assert latest.compact_generation == 1
    assert latest.compact_checkpoint_id == "ckpt-winner"
    assert latest.loaded_tool_names == ("a",)


def test_cancel_and_measure_failure_preserve_durable_state(tmp_path, monkeypatch):
    def cancel_check():
        raise ToolCancelled("user stopped")

    with pytest.raises(ToolCancelled):
        plan_compact_tool_headroom(
            ("cold", "keep"),
            baseline_tokens=110_000,
            baseline_projection=ConversationCompactProjection(110_000, object()),
            target_tokens=30_000,
            input_ceiling_tokens=103_000,
            measure=lambda _c: (20_000, ConversationCompactProjection(20_000, object(), effective_loaded_tool_names_applied=True)),
            cold_tool_names=("cold",),
            interrupt_check=cancel_check,
        )

    agent, store, thread, _snap, _specs = _agent_and_thread(
        tmp_path, ("keep",), {"keep": 200},
    )
    _append_messages(store, thread.thread_id)
    cancelled = False

    def summarize(_req):
        nonlocal cancelled
        cancelled = True
        return ModelResponse(text="关键摘要。", backend="fake")

    monkeypatch.setattr(compact_request_budget, "generate_auxiliary_model_response", summarize)
    with pytest.raises((ToolCancelled, InterruptedError)):
        prepare_conversation_context(
            agent,
            store,
            store.threads.load(thread.thread_id),
            options=ConversationCompactOptions(
                force=True,
                interrupt_check=lambda: (_ for _ in ()).throw(ToolCancelled("stop")) if cancelled else None,
                provider_surface=ConversationCompactProviderSurface("prefix", None, "sys"),
            ),
        )
    after = store.threads.load(thread.thread_id)
    assert after.compact_generation == 0
    assert after.compact_consecutive_failures == 0
    assert after.loaded_tool_names == ("keep",)


def test_replan_reuses_summary_without_second_llm_call(tmp_path, monkeypatch, carried_case):  # noqa: F811
    # 1) Transcript track: 2 concurrent tool additions during commit loop still consume only 1 LLM summary call.
    agent, store, thread, _snap, _specs = _agent_and_thread(
        tmp_path, ("keep",), {"keep": 200, "extra_1": 200, "extra_2": 200}, pins=("keep",),
    )
    _append_messages(store, thread.thread_id)
    params = SimpleNamespace(task_attributes={"conversation_thread_id": thread.thread_id})
    llm_calls = 0

    def summarize(_req):
        nonlocal llm_calls
        llm_calls += 1
        assert record_session_discovered_tools(agent, ("extra_1",), params=params, native=True)
        return ModelResponse(text="唯一摘要复用。", backend="fake")

    monkeypatch.setattr(compact_request_budget, "generate_auxiliary_model_response", summarize)
    orig_update = store.threads.update_compact_state
    inject_second = True

    def wrapped_update(*a, **k):
        nonlocal inject_second
        try:
            return orig_update(*a, **k)
        except CompactToolStateConflictError:
            if inject_second:
                inject_second = False
                assert record_session_discovered_tools(agent, ("extra_2",), params=params, native=True)
            raise

    monkeypatch.setattr(store.threads, "update_compact_state", wrapped_update)
    res = prepare_conversation_context(
        agent,
        store,
        store.threads.load(thread.thread_id),
        options=ConversationCompactOptions(
            force=True,
            provider_surface=ConversationCompactProviderSurface("prefix", None, "sys"),
        ),
    )
    assert res.compacted and llm_calls == 1
    assert res.thread.summary.startswith("唯一摘要复用。")
    assert set(res.thread.loaded_tool_names) == {"keep", "extra_1", "extra_2"}

    # 2) Active-turn track: same 1-LLM summary reuse across CAS conflict
    case_params = SimpleNamespace(task_attributes={"conversation_thread_id": carried_case.thread.thread_id})
    orig_active_update = carried_case.store.threads.update_compact_state
    conflict_seen = 0

    def active_update_wrapper(*a, **k):
        nonlocal conflict_seen
        if conflict_seen == 0:
            conflict_seen += 1
            record_session_discovered_tools(carried_case.agent, ("late_active_native",), params=case_params, native=True)
        return orig_active_update(*a, **k)

    monkeypatch.setattr(carried_case.store.threads, "update_compact_state", active_update_wrapper)
    active_res = _active_compact(carried_case)
    assert active_res.compacted and len(carried_case.summaries) == 1
    assert "late_active_native" in active_res.thread.loaded_tool_names


def test_generation_zero_and_legacy_thread_migration(tmp_path, monkeypatch):
    monkeypatch.setattr(
        compact_request_budget,
        "generate_auxiliary_model_response",
        lambda _req: ModelResponse(text="关键摘要。", backend="fake"),
    )
    agent, store, thread, _snap, _specs = _agent_and_thread(
        tmp_path,
        ("cold_legacy", "keep"),
        {"cold_legacy": 200, "keep": 200, "legacy_unshown": 200},
    )
    # Strip modern discovery/exhaustion keys to mimic legacy gen-0 thread.
    thread = store.threads.update_atomic(
        thread.thread_id,
        lambda t: replace(
            t,
            compact_generation=0,
            loaded_tool_names=("cold_legacy", "keep"),
            metadata={"discovered_tool_history": ["cold_legacy", "keep", "legacy_unshown"]},
        ),
    )
    _append_messages(store, thread.thread_id)
    res = prepare_conversation_context(
        agent,
        store,
        store.threads.load(thread.thread_id),
        options=ConversationCompactOptions(
            force=True,
            provider_surface=ConversationCompactProviderSurface("prefix", None, "sys"),
        ),
    )
    assert res.compacted and res.thread.compact_generation == 1
    assert res.thread.loaded_tool_names == ("cold_legacy", "keep")
    assert res.thread.metadata[PENDING_DISCOVERED_TOOLS_KEY] == ["legacy_unshown"]
