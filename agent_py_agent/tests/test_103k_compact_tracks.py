from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core import _tool_loop_service as service
from agent_py_agent.agent.agent_core._runtime_params import ToolLoopExecuteParams
from agent_py_agent.agent.agent_core.model.context_pressure import (
    model_visible_context_snapshot,
    preflight_context_pressure_response,
    record_provider_context_observation,
)
from agent_py_agent.agent.agent_core.runtime.context_compactor import runtime_compact_policy
from agent_py_agent.agent.agent_core.tool_request_projection import project_tool_loop_request
from agent_py_agent.agent.backends.base import ModelResponse
from agent_py_agent.agent.conversation import compact_request_budget
from agent_py_agent.agent.conversation.active_turn_compact import (
    ActiveTurnArchiveCompactRequest,
    compact_carried_active_turn_archive,
)
from agent_py_agent.agent.conversation.compact import (
    ConversationCompactOptions,
    prepare_conversation_context,
)
from agent_py_agent.agent.conversation.compact_calibration import (
    CALIBRATION_SCOPE_CURRENT_RUN,
    CALIBRATION_SCOPE_DURABLE_THREAD,
    CompactRequestCalibration,
    calibrated_compact_request_tokens,
)
from agent_py_agent.agent.conversation.compact_guard import ConversationCompactError
from agent_py_agent.agent.conversation.compact_projection import ConversationCompactProjection
from agent_py_agent.agent.conversation.compact_provider_surface import (
    ConversationCompactProviderSurface,
)
from agent_py_agent.agent.conversation.live_tool_compact import (
    LiveToolCompactBinding,
    LiveToolCompactCommitRequest,
    commit_live_tool_compact,
)
from agent_py_agent.agent.conversation.models import ConversationHistorySeed
from agent_py_agent.agent.conversation.tool_discovery import (
    PENDING_DISCOVERED_TOOLS_KEY,
    adopt_committed_loop_tool_names,
    build_discovered_tool_micro_schemas,
    freeze_compact_tool_state,
    record_session_discovered_tools,
    runtime_tool_surface_fingerprint,
)
from agent_py_agent.agent.tooling.models import ToolModelHints, ToolModelSpec
from agent_py_agent.agent.tooling.runtime_contracts import (
    ProviderToolCapability,
    ToolProtocolSnapshot,
)
from agent_py_agent.tests.test_active_turn_compact_projection import _compact as _active_compact
from agent_py_agent.tests.test_active_turn_compact_projection import carried_case  # noqa: F401
from agent_py_agent.tests.test_b2w2b_s208_compact_admission import (
    _CEILING,
    _agent_and_thread,
    _recovery_case,
)
from agent_py_agent.tests.test_b2w2b_s208_ported_invariants import (
    _attach_deferrable_search_registry,
)


def test_transcript_projected_committed_outgoing_tables_agree(tmp_path, monkeypatch):
    monkeypatch.setattr(
        compact_request_budget,
        "generate_auxiliary_model_response",
        lambda _req: ModelResponse(text="关键摘要。", backend="fake"),
    )
    agent, store, thread, params, prompt, recovery = _recovery_case(
        tmp_path,
        ("cold_extra", "keep"),
        padding_words=180_000,
        sizes={"cold_extra": 220_000, "keep": 300, "late": 300},
        pending=("late",),
        observation=(1_000, 1_200),
    )
    thread = store.threads.update_atomic(
        thread.thread_id,
        lambda t: replace(t, metadata={**t.metadata, "pinned_tool_names": ["keep"]}),
    )
    recovery.source = replace(recovery.source, thread=thread)
    recovery.host_state = thread
    snapshot = _attach_deferrable_search_registry(
        agent, {"cold_extra": 220_000, "keep": 300, "late": 300}, deferred=frozenset({"cold_extra", "late"}),
    )
    from agent_py_agent.agent.prompting_parts.builder import PromptBuildRequest, ToolSections

    params = replace(params, tool_runtime_snapshot=snapshot)
    prompt = recovery.render(agent, params, PromptBuildRequest(
        user_prompt=params.user_prompt, memories=[], inject=["# Conversation Context\n旧会话"], prompt_files=[],
        system_prompt_override=None, context_scope="default", workspace_context_override="",
        tools=ToolSections(native_tool_use=True), clock_context_override="", stable_sections=None,
    ))
    new_params, new_prompt = recovery.select(agent, params, prompt)
    committed = store.threads.load(thread.thread_id)
    assert committed.loaded_tool_names == ("keep",)
    assert committed.metadata[PENDING_DISCOVERED_TOOLS_KEY] == ["late"]
    assert set(new_params.loaded_tool_names) == {"keep"}
    outgoing = project_tool_loop_request(recovery.resolved_input)
    assert [t["name"] for t in outgoing.tools] == ["tool_search", "keep"]
    assert preflight_context_pressure_response(SimpleNamespace(agent=agent, params=new_params, prompt=new_prompt)) is None


def test_active_turn_projected_committed_outgoing_tables_agree(carried_case):  # noqa: F811
    case = carried_case
    agent, store, thread = case.agent, case.store, case.thread
    specs = [
        ToolModelSpec("cold_a", "cold a", {"type": "object", "properties": {}},
                      hints=ToolModelHints(category="deferred", default_deferred=True, deferred_summary="ca")),
        ToolModelSpec("keep", "keep tool", {"type": "object", "properties": {}}, hints=ToolModelHints(category="core")),
    ]
    from agent_py_agent.tests.test_103k_compact_valve import _search_capable_registry

    registry, snapshot, _ = _search_capable_registry(specs)
    agent.tools = registry
    agent._tool_runtime_snapshot = lambda: snapshot
    thread = store.threads.update_atomic(
        thread.thread_id,
        lambda t: replace(
            t,
            loaded_tool_names=("cold_a", "keep"),
            metadata={**t.metadata, "discovered_tool_history": ["cold_a", "keep"], "pinned_tool_names": ["keep"]},
        ),
    )
    case.thread = thread
    policy = runtime_compact_policy(agent, thread=thread)
    seen: list[tuple[str, ...] | None] = []

    def projector(summary, retained, generation, *, active_loaded_tool_names=None):
        del summary, retained, generation
        seen.append(tuple(active_loaded_tool_names) if active_loaded_tool_names is not None else None)
        toks = (
            policy.recovery_target_tokens + 2_000
            if active_loaded_tool_names is None or "cold_a" in active_loaded_tool_names
            else policy.recovery_target_tokens - 2_000
        )
        return ConversationCompactProjection(
            toks,
            object(),
            effective_loaded_tool_names_applied=active_loaded_tool_names is not None,
            admitted_loaded_tool_names=active_loaded_tool_names,
        )

    res = _active_compact(case, request_projector=projector, projected_tokens_before=policy.trigger_tokens + 5_000)
    assert res.compacted
    assert seen[-1] == ("keep",)
    assert res.thread.loaded_tool_names == ("keep",)


def test_live_projected_committed_outgoing_tables_agree(tmp_path):
    agent, store, thread, _snap, _specs = _agent_and_thread(
        tmp_path, ("t1", "t2"), {"t1": 200, "t2": 200}, pins=("t2",),
    )
    policy = runtime_compact_policy(agent, thread=thread)
    binding = LiveToolCompactBinding(store=store, thread=thread)
    fp = runtime_tool_surface_fingerprint(agent, thread=thread)
    state = freeze_compact_tool_state(thread, runtime_surface_fingerprint=fp)
    ref_old = {"run_id": "r1", "attempt_id": "a1", "turn_id": "t1", "call_id": "c-old"}
    ref_keep = {"run_id": "r1", "attempt_id": "a1", "turn_id": "t1", "call_id": "c-keep"}

    # Even if pending additions arrived, committed live table matches admitted plan when CAS expected_tool_state is supplied.
    params = SimpleNamespace(task_attributes={"conversation_thread_id": thread.thread_id})
    assert record_session_discovered_tools(agent, ("late_pending",), params=params, native=False)

    updated = commit_live_tool_compact(
        agent,
        binding,
        LiveToolCompactCommitRequest(
            summary="live summary",
            source_tool_call_ids=("c-old",),
            retained_tool_call_ids=("c-keep",),
            projected_tokens_before=40_000,
            projected_tokens_after=20_000,
            policy=policy,
            request_id="req-live",
            attempt_id="att-live",
            source_tool_refs=(ref_old,),
            retained_tool_refs=(ref_keep,),
            kept_loaded_tool_names=("t1", "t2"),
            expected_tool_state=state,
            current_runtime_surface_fingerprint=fp,
        ),
    )
    assert updated.loaded_tool_names == ("t1", "t2")
    assert updated.metadata[PENDING_DISCOVERED_TOOLS_KEY] == ["late_pending"]


def test_native_projected_committed_outgoing_tables_agree(tmp_path, monkeypatch):
    agent, store, thread, _snap, _specs = _agent_and_thread(
        tmp_path, ("cold_extra", "keep"), {"cold_extra": 160_000, "keep": 300, "late": 300},
        pins=("keep",), pending=("late",),
    )
    snapshot = _attach_deferrable_search_registry(
        agent, {"cold_extra": 160_000, "keep": 300, "late": 300}, deferred=frozenset({"cold_extra", "late"}),
    )
    prompt = "继续。" + ("p " * 150_000)
    params = ToolLoopExecuteParams(
        user_prompt=prompt, memories=[], runtime_injections=[], prompt_files=[], tool_catalog_section="",
        tool_recommendations_section="", tool_context=[], effective_on_chunk=None, allowed_tools=None,
        write_boundary=None, task_attributes={"conversation_thread_id": thread.thread_id}, request_id="req-nat-1",
        run_id="run-nat-1", task_id="", one_shot_tool_calls=set(), executed_tools=[], archive_tool_calls=[],
        loaded_tool_names={"cold_extra", "keep"}, live_archive_state={"loaded_tool_order": ("cold_extra", "keep")},
        tool_runtime_snapshot=snapshot,
        tool_protocol_snapshot=ToolProtocolSnapshot(
            "run-nat-1", "native", ProviderToolCapability("fake", "local://fake", "fake-model", False, True, "test")),
        conversation_history_seed=ConversationHistorySeed(messages=(), compact_summary="", compact_generation=0),
    )
    before = model_visible_context_snapshot(agent, params, prompt)
    cal = CompactRequestCalibration(before.raw_estimated_tokens, before.raw_estimated_tokens, before.context_surface_fingerprint, 0, CALIBRATION_SCOPE_CURRENT_RUN)
    policy = runtime_compact_policy(agent, thread=thread)
    monkeypatch.setattr(service, "reduce_native_compact_candidate",
                        lambda *_a, **_k: SimpleNamespace(dropped_pairs=1, after_tokens=before.raw_estimated_tokens))
    for fn_name in ("_publish_native_ir_compaction", "_emit_native_compact_progress", "_emit_native_compact_failed"):
        monkeypatch.setattr(service, fn_name, lambda *_a, **_k: None)
    monkeypatch.setattr(service, "_native_compact_progress_values", lambda *_a, **_k: {})
    monkeypatch.setattr(service, "_native_tool_result_count", lambda *_a: 0)
    source_ref = {"run_id": "run-nat-1", "attempt_id": "att-1", "turn_id": "turn-1", "call_id": "c1"}
    plan = SimpleNamespace(
        semantic_summary="摘要", progress_generation=1, progress_operation_id="op-nat-1",
        progress_source_kind="active_turn", progress_commit_authority="conversation", provider_compaction=None,
        target_tokens=policy.recent_tail_tokens, trigger_tokens=policy.trigger_tokens,
        recovery_target_tokens=policy.recovery_target_tokens, covered_tool_identities=None,
        binding=LiveToolCompactBinding(store=store, thread=thread), policy=policy, calibration=cal,
        prompt=prompt, before_tokens=before.raw_estimated_tokens + 5_000, before_call_ids=("c1",),
        before_tool_refs=(source_ref,), forced=False, summary_call=None,
    )
    assert service._apply_native_compact_plan(
        agent,
        params,
        lambda: calibrated_compact_request_tokens(
            model_visible_context_snapshot(agent, params, prompt).raw_estimated_tokens, cal,
        ),
        plan,
    ) == 1
    committed = store.threads.load(thread.thread_id)
    assert committed.loaded_tool_names == ("keep",)
    assert params.loaded_tool_names == {"keep"}
    after = model_visible_context_snapshot(agent, params, prompt)
    assert after.current_tokens < _CEILING


def test_all_tracks_use_same_target_ceiling_and_calibration(tmp_path, monkeypatch, carried_case):  # noqa: F811
    monkeypatch.setattr(
        compact_request_budget,
        "generate_auxiliary_model_response",
        lambda _req: ModelResponse(text="关键摘要。", backend="fake"),
    )
    cal = CompactRequestCalibration(100_000, 120_000, "s" * 64, 0, CALIBRATION_SCOPE_DURABLE_THREAD)

    # Track 1: transcript rejects over-ceiling calibrated candidate even if raw < ceiling
    agent, store, thread, _snap, _specs = _agent_and_thread(tmp_path / "t1", ("a",), {"a": 200}, pins=("a",))
    for i in range(4):
        store.messages.append({
            "thread_id": thread.thread_id,
            "role": "user" if i % 2 == 0 else "assistant",
            "content": f"m{i} " + ("w " * 100),
            "message_id": f"m-{i}",
        })
    policy = runtime_compact_policy(agent, thread=thread)
    from agent_py_agent.agent.conversation.compact import _compact_request_input_ceiling

    ceiling = _compact_request_input_ceiling(agent, policy)
    raw_over_cal = ceiling - 10_000  # raw < ceiling, calibrated (1.2x) >= ceiling

    with pytest.raises(ConversationCompactError) as tr_err:
        prepare_conversation_context(
            agent,
            store,
            store.threads.load(thread.thread_id),
            options=ConversationCompactOptions(
                force=True,
                calibration=cal,
                request_projector=lambda view: ConversationCompactProjection(
                    ceiling + 10_000 if not view.is_candidate else raw_over_cal,
                    object(),
                    effective_loaded_tool_names_applied=view.active_loaded_tool_names is not None,
                    admitted_loaded_tool_names=view.active_loaded_tool_names,
                ),
                provider_surface=ConversationCompactProviderSurface("prefix", None, "sys"),
            ),
        )
    assert tr_err.value.code == "COMPACT_CANDIDATE_TOO_LARGE"

    # Track 2: active_turn rejects same calibrated boundary
    with pytest.raises(ConversationCompactError) as act_err:
        _active_compact(
            carried_case,
            calibration=cal,
            projected_tokens_before=ceiling + 10_000,
            request_projector=lambda *_a, **kw: ConversationCompactProjection(
                raw_over_cal,
                object(),
                effective_loaded_tool_names_applied=kw.get("active_loaded_tool_names") is not None,
                admitted_loaded_tool_names=kw.get("active_loaded_tool_names"),
            ),
        )
    assert act_err.value.code == "COMPACT_CANDIDATE_TOO_LARGE"


def test_running_loop_does_not_readd_evicted_cold_names():
    container_before = ["cold_evicted", "held_tool", "keep"]
    params = SimpleNamespace(
        loaded_tool_names=list(container_before),
        live_archive_state={"loaded_tool_order": ("cold_evicted", "held_tool", "keep")},
        archive_tool_calls=[{"tool": "held_tool"}],
        tool_runtime_snapshot=SimpleNamespace(
            specs=tuple(SimpleNamespace(name=n) for n in ("cold_evicted", "held_tool", "keep")),
        ),
    )
    adopted = adopt_committed_loop_tool_names(
        params, baseline=("cold_evicted", "held_tool", "keep"), committed=("keep",),
    )
    assert list(adopted) == ["keep", "held_tool"]
    assert "cold_evicted" not in adopted
    assert params.loaded_tool_names == container_before


def test_pin_true_pending_tool_remains_callable_via_disclosure(tmp_path):
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.agent.tooling.models import BaseTool, ToolRuntimePolicy

    real_agent = SimpleAgent(AgentConfig(tool_discovery_cache_pin_enabled=True), tmp_path / "root")
    base_policy = ToolRuntimePolicy(effect_resolver=real_agent.tools.tools["read_file"].runtime_policy.effect_resolver)

    class _PendingTool(BaseTool):
        def __init__(self, spec: ToolModelSpec) -> None:
            self.model_spec = spec
            self.runtime_policy = base_policy

        def execute(self, arguments, context):
            del arguments, context
            return "ok"

    real_agent.tools.register(_PendingTool(ToolModelSpec(
        "pending_tool",
        "pending tool",
        {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]},
        hints=ToolModelHints(category="deferred", default_deferred=True, deferred_summary="pending tool"),
    )))
    store = real_agent.conversation_store
    thread = store.threads.get_or_create({
        "canonical_user_id": "local/pin_disclosure",
        "channel": "test",
        "channel_conversation_id": "pin_disclosure",
        "channel_user_id": "local/pin_disclosure",
    })
    thread = store.threads.update_atomic(
        thread.thread_id,
        lambda t: replace(t, loaded_tool_names=("read_file",), metadata={**t.metadata, "discovered_tool_history": ["read_file"]}),
    )
    params = SimpleNamespace(task_attributes={"conversation_thread_id": thread.thread_id})
    assert record_session_discovered_tools(real_agent, ("pending_tool",), params=params, native=False)
    loaded_thread = store.threads.load(thread.thread_id)
    assert loaded_thread.loaded_tool_names == ("read_file",)
    assert loaded_thread.metadata[PENDING_DISCOVERED_TOOLS_KEY] == ["pending_tool"]
    snap = real_agent.tools.runtime_snapshot()
    micro = build_discovered_tool_micro_schemas(
        snap,
        loaded_thread.metadata[PENDING_DISCOVERED_TOOLS_KEY],
    )
    assert [m["name"] for m in micro] == ["pending_tool"]


def test_unchanged_irreducible_state_does_not_recompact_loop(tmp_path, monkeypatch):
    llm_calls = 0

    def counting_summarizer(_req):
        nonlocal llm_calls
        llm_calls += 1
        return ModelResponse(text="关键摘要。", backend="fake")

    monkeypatch.setattr(compact_request_budget, "generate_auxiliary_model_response", counting_summarizer)
    agent, store, thread, _snap, _specs = _agent_and_thread(tmp_path, ("keep",), {"keep": 200}, pins=("keep",))
    for i in range(4):
        store.messages.append({
            "thread_id": thread.thread_id,
            "role": "user" if i % 2 == 0 else "assistant",
            "content": f"m{i} " + ("w " * 120),
            "message_id": f"m-{i}",
        })
    policy = runtime_compact_policy(agent, thread=thread)
    from agent_py_agent.agent.conversation.compact import _compact_request_input_ceiling

    ceiling = _compact_request_input_ceiling(agent, policy)

    # Candidate stays > recovery_target_tokens yet < ceiling -> commits once cleanly with target_unreachable signature
    def projector(view):
        if not view.is_candidate:
            return ConversationCompactProjection(ceiling + 10_000, material=object())
        return ConversationCompactProjection(
            policy.recovery_target_tokens + 2_000,
            material=object(),
            effective_loaded_tool_names_applied=view.active_loaded_tool_names is not None,
            admitted_loaded_tool_names=view.active_loaded_tool_names,
        )

    opts = ConversationCompactOptions(
        force=True,
        request_projector=projector,
        provider_surface=ConversationCompactProviderSurface("prefix", None, "sys"),
    )
    first = prepare_conversation_context(agent, store, store.threads.load(thread.thread_id), options=opts)
    assert first.compacted and llm_calls == 1

    # Second run on identical irreducible state must NOT re-call LLM summarizer!
    second = prepare_conversation_context(agent, store, store.threads.load(thread.thread_id), options=opts)
    assert not second.compacted and llm_calls == 1

    # Append a new compressible user message -> resets exhaustion signature automatically and retries!
    store.messages.append({
        "thread_id": thread.thread_id,
        "role": "user",
        "content": "new work " + ("w " * 120),
        "message_id": "m-new",
    })
    third = prepare_conversation_context(agent, store, store.threads.load(thread.thread_id), options=opts)
    assert third.compacted and llm_calls == 2


def test_next_outbound_uses_committed_surface_calibration(tmp_path, monkeypatch):
    monkeypatch.setattr(
        compact_request_budget,
        "generate_auxiliary_model_response",
        lambda _req: ModelResponse(text="关键摘要。", backend="fake"),
    )
    agent, store, thread, params, prompt, recovery = _recovery_case(
        tmp_path,
        ("cold_extra", "keep"),
        padding_words=180_000,
        sizes={"cold_extra": 220_000, "keep": 300},
        observation=(1_000, 1_200),
    )
    snapshot = _attach_deferrable_search_registry(
        agent, {"cold_extra": 220_000, "keep": 300}, deferred=frozenset({"cold_extra"}),
    )
    from agent_py_agent.agent.prompting_parts.builder import PromptBuildRequest, ToolSections

    params = replace(params, tool_runtime_snapshot=snapshot)
    prompt = recovery.render(agent, params, PromptBuildRequest(
        user_prompt=params.user_prompt, memories=[], inject=["# Conversation Context\n旧会话"], prompt_files=[],
        system_prompt_override=None, context_scope="default", workspace_context_override="",
        tools=ToolSections(native_tool_use=True), clock_context_override="", stable_sections=None,
    ))
    initial = model_visible_context_snapshot(agent, replace(params, live_archive_state=dict(params.live_archive_state)), prompt)
    assert record_provider_context_observation(
        agent, params, raw_estimated_tokens=1_000, context_surface_fingerprint=initial.context_surface_fingerprint,
        response=SimpleNamespace(usage={"input_tokens": 1_200}),
    )
    before_fp = initial.context_surface_fingerprint
    new_params, new_prompt = recovery.select(agent, params, prompt)
    after = model_visible_context_snapshot(agent, new_params, new_prompt)
    rebased = new_params.live_archive_state["_provider_context_observation"]
    assert rebased["context_surface_fingerprint"] == after.context_surface_fingerprint != before_fp
    assert preflight_context_pressure_response(SimpleNamespace(agent=agent, params=new_params, prompt=new_prompt)) is None
