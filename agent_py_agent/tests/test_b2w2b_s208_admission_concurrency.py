# LLM: IC-R3-ADMISSION 双 ABI 正向保序与并发交错回归：覆盖 transcript、active_turn、live、native 四轨在
#   现有 pending 重搜、全新 pending 发现、pin/顺序变更与并发暴露新增下的 CAS 精确表一致、锁外重规划与拒收不推进代次。
# 模块用途: 将 P1-04 并发探针转正为正向不变量测试，并在真实 Store/CAS/完整投影/采用与发送预检上锁死四轨并发合同。
from __future__ import annotations

import threading
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core import _tool_loop_service as service
from agent_py_agent.agent.agent_core._runtime_params import ToolLoopExecuteParams
from agent_py_agent.agent.agent_core.model.context_pressure import (
    model_visible_context_snapshot,
    preflight_context_pressure_response,
)
from agent_py_agent.agent.agent_core.runtime.context_compactor import runtime_compact_policy
from agent_py_agent.agent.agent_core.tool_request_projection import project_tool_loop_request
from agent_py_agent.agent.backends.base import ModelResponse
from agent_py_agent.agent.conversation import compact, compact_request_budget, live_tool_compact
from agent_py_agent.agent.conversation.compact import (
    ConversationCompactOptions,
    prepare_conversation_context,
)
from agent_py_agent.agent.conversation.compact_calibration import (
    CALIBRATION_SCOPE_CURRENT_RUN,
    CompactRequestCalibration,
    calibrated_compact_request_tokens,
)
from agent_py_agent.agent.conversation.compact_guard import ConversationCompactError
from agent_py_agent.agent.conversation.compact_projection import ConversationCompactProjection
from agent_py_agent.agent.conversation.compact_provider_surface import (
    ConversationCompactProviderSurface,
)
from agent_py_agent.agent.conversation.compact_tool_admission import (
    CompactToolStateConflictError,
    freeze_compact_tool_state,
)
from agent_py_agent.agent.conversation.live_tool_compact import (
    LiveToolCompactBinding,
    LiveToolCompactCommitRequest,
    commit_live_tool_compact,
)
from agent_py_agent.agent.conversation.models import ConversationHistorySeed
from agent_py_agent.agent.conversation.runtime import (
    BackgroundRunRequest,
    _background_claim_scope_id,
    _background_task_attributes,
)
from agent_py_agent.agent.conversation.tool_discovery import (
    MAX_SESSION_DISCOVERED_TOOLS,
    PENDING_DISCOVERED_TOOLS_KEY,
    compact_discovered_tools,
    persist_discovered_tools,
    record_session_discovered_tools,
    runtime_tool_surface_fingerprint,
)
from agent_py_agent.agent.tooling.runtime_contracts import (
    ProviderToolCapability,
    ToolProtocolSnapshot,
)
from agent_py_agent.tests.test_active_turn_compact_projection import _compact as _active_compact
from agent_py_agent.tests.test_active_turn_compact_projection import (
    carried_case,  # noqa: F401
)
from agent_py_agent.tests.test_b2w2b_s208_compact_admission import (
    _SUMMARY,
    _agent_and_thread,
    _recovery_case,
)
from agent_py_agent.tests.test_b2w2b_s208_ported_invariants import (
    _attach_deferrable_search_registry,
)


def _append_messages(store, thread_id: str, count: int = 4) -> None:
    for idx in range(count):
        store.messages.append({
            "thread_id": thread_id,
            "role": "user" if idx % 2 == 0 else "assistant",
            "content": f"conc-{idx} " + ("w " * 200),
            "message_id": f"conc-m-{idx}-{store.threads.load(thread_id).compact_generation}",
        })


def _make_native_turn_params(agent, thread, snapshot, prompt: str, *, loaded: tuple[str, ...]):
    return ToolLoopExecuteParams(
        user_prompt=prompt,
        memories=[],
        runtime_injections=[],
        prompt_files=[],
        tool_catalog_section="",
        tool_recommendations_section="",
        tool_context=[],
        effective_on_chunk=None,
        allowed_tools=None,
        write_boundary=None,
        task_attributes={"conversation_thread_id": thread.thread_id},
        request_id="req-nat-conc",
        run_id="run-nat-conc",
        task_id="",
        one_shot_tool_calls=set(),
        executed_tools=[],
        archive_tool_calls=[],
        loaded_tool_names=set(loaded),
        live_archive_state={"loaded_tool_order": tuple(loaded)},
        tool_runtime_snapshot=snapshot,
        tool_protocol_snapshot=ToolProtocolSnapshot(
            "run-nat-conc",
            "native",
            ProviderToolCapability("fake", "local://fake", "fake-model", False, True, "test"),
        ),
        conversation_history_seed=ConversationHistorySeed(messages=(), compact_summary="", compact_generation=0),
    )


def _make_native_plan(agent, store, thread, params, prompt: str, policy, calibration, before_tokens: int):
    source_ref = {"run_id": "run-nat-conc", "attempt_id": "att-1", "turn_id": "turn-1", "call_id": "call-old"}
    return service._NativeCompactPlan(
        policy=policy,
        binding=LiveToolCompactBinding(store=store, thread=thread),
        trigger_tokens=policy.trigger_tokens,
        recovery_target_tokens=policy.recovery_target_tokens,
        target_tokens=policy.recent_tail_tokens,
        before_tokens=before_tokens,
        before_call_ids=("call-old",),
        before_tool_refs=(source_ref,),
        semantic_summary="摘要",
        progress_generation=1,
        progress_operation_id="op-nat-conc",
        progress_source_kind="active_turn",
        progress_commit_authority="conversation",
        forced=False,
        provider_compaction=None,
        calibration=calibration,
        prompt=prompt,
        covered_tool_identities=None,
        summary_call=None,
    )


def _patch_native_side_effects(monkeypatch, candidate_tokens: int) -> None:
    monkeypatch.setattr(
        service,
        "reduce_native_compact_candidate",
        lambda *_a, **_k: SimpleNamespace(dropped_pairs=1, after_tokens=candidate_tokens),
    )
    for fn_name in ("_publish_native_ir_compaction", "_emit_native_compact_progress", "_emit_native_compact_failed"):
        monkeypatch.setattr(service, fn_name, lambda *_a, **_k: None)
    monkeypatch.setattr(service, "_native_compact_progress_values", lambda *_a, **_k: {})
    monkeypatch.setattr(service, "_native_tool_result_count", lambda *_a: 0)


# ---------------------------------------------------------------------------------------------------------------
# 1. P1-04 正向预言：移植 test_admission_research.py 场景，在真实 Store/CAS/投影/采用/预检上验证永不提交超限请求
# ---------------------------------------------------------------------------------------------------------------


def test_p104_oracle_existing_pending_research_preserves_admitted_table_and_passes_preflight(tmp_path, monkeypatch):
    monkeypatch.setattr(
        compact_request_budget,
        "generate_auxiliary_model_response",
        lambda _request: ModelResponse(text=_SUMMARY, backend="fake"),
    )
    names = tuple(f"base_{i:02d}" for i in range(31))
    sizes = {**dict.fromkeys(names, 40), "large_pending": 200_000, "small_pending": 40}
    agent, store, thread, params, prompt, recovery = _recovery_case(
        tmp_path,
        names,
        padding_words=140_000,
        sizes=sizes,
        pending=("large_pending", "small_pending"),
        observation=(1_000_000, 1_000_000),
    )
    agent.config.tool_discovery_cache_pin_enabled = True
    now = time.time()
    task_id = "detached-review"
    store.tasks.bind({
        "thread_id": thread.thread_id,
        "task_id": task_id,
        "goal": "Review current work",
        "status": "active",
        "work_kind": "audit",
        "work_name": "Review",
        "duration_seconds": 600,
        "cancellation_scope": "detached",
        "now": now,
    })
    claim_scope = _background_claim_scope_id(store, thread.thread_id, task_id)
    assert claim_scope and claim_scope != thread.thread_id
    background_claim = store.claims.acquire({
        "thread_id": thread.thread_id,
        "claim_scope_id": claim_scope,
        "task_id": task_id,
        "reason": "audit_progress",
        "lease_seconds": 90,
        "now": now,
    })
    foreground_claim = store.claims.acquire({
        "thread_id": thread.thread_id,
        "task_id": "foreground-review",
        "reason": "gateway_foreground_turn",
        "lease_seconds": 90,
        "now": now,
    })
    assert background_claim is not None and foreground_claim is not None
    attrs = _background_task_attributes(
        thread.thread_id,
        BackgroundRunRequest(thread_id=thread.thread_id, task_id=task_id, reason="audit_progress"),
        agent,
        thread=thread,
    )
    assert attrs["conversation_thread_id"] == thread.thread_id
    assert attrs["conversation_cancellation_scope"] == "detached"
    assert not attrs.get("agent_thread_id")

    start, finished = threading.Event(), threading.Event()
    errors: list[str] = []
    admitted: list[dict[str, object]] = []
    original_admit = compact._with_admitted_tool_table

    def capture_admission(request, candidate):
        result = original_admit(request, candidate)
        selected = result.kept_loaded_tool_names
        if selected is None:
            selected = result.effective_loaded_tool_names
        if selected is None:
            selected = tuple(request.thread.loaded_tool_names)
        admitted.append({"tokens": result.projected_tokens_after, "loaded": tuple(selected)})
        return result

    monkeypatch.setattr(compact, "_with_admitted_tool_table", capture_admission)

    def concurrent_discovery():
        if not start.wait(30):
            errors.append("checkpoint event not reached")
            finished.set()
            return
        try:
            persist_discovered_tools(
                agent,
                SimpleNamespace(task_attributes=attrs),
                {
                    "tool": "tool_search",
                    "tool_round": 1,
                    "tool_result_envelope": {"tool_search": {"loaded_tool_names": ["large_pending", "fresh_pending"]}},
                },
            )
        except BaseException as exc:  # noqa: BLE001
            errors.append(f"{type(exc).__name__}: {exc}")
        finally:
            finished.set()

    original_write = compact.write_compact_checkpoint

    def checkpoint_then_discovery(*args, **kwargs):
        result = original_write(*args, **kwargs)
        start.set()
        assert finished.wait(30)
        assert not errors
        return result

    monkeypatch.setattr(compact, "write_compact_checkpoint", checkpoint_then_discovery)
    worker = threading.Thread(target=concurrent_discovery, daemon=True)
    worker.start()
    new_params, new_prompt = recovery.select(agent, params, prompt)
    worker.join(10)

    current = store.threads.require(thread.thread_id)
    actual = model_visible_context_snapshot(agent, new_params, new_prompt)
    preflight = preflight_context_pressure_response(
        SimpleNamespace(agent=agent, params=new_params, prompt=new_prompt),
    )
    policy = runtime_compact_policy(agent, thread=current)
    outgoing = project_tool_loop_request(recovery.resolved_input)

    assert MAX_SESSION_DISCOVERED_TOOLS == 32
    assert recovery.committed and current.compact_generation == 1
    assert admitted and admitted[-1]["loaded"] == names
    assert admitted[-1]["tokens"] < policy.recovery_target_tokens
    assert current.loaded_tool_names == names
    assert "large_pending" not in current.loaded_tool_names
    assert [tool["name"] for tool in outgoing.tools] == list(names)
    assert actual.current_tokens < policy.trigger_tokens
    assert preflight is None
    assert set(current.metadata[PENDING_DISCOVERED_TOOLS_KEY]) == {"small_pending", "large_pending", "fresh_pending"}
    assert current.metadata["discovered_tool_history"][-2:] == ["large_pending", "fresh_pending"]
    assert current.metadata["discovered_tool_revisions"]["large_pending"] >= 1
    assert current.metadata["discovered_tool_revisions"]["fresh_pending"] >= 1


# ---------------------------------------------------------------------------------------------------------------
# 2. 四轨（transcript / active_turn / live / native）在现有 pending 重搜与全新 pending 发现下均保持精确准入表
# ---------------------------------------------------------------------------------------------------------------


def test_all_four_tracks_preserve_exact_admitted_table_under_pending_interleavings(tmp_path, monkeypatch, carried_case):  # noqa: F811
    monkeypatch.setattr(
        compact_request_budget,
        "generate_auxiliary_model_response",
        lambda _request: ModelResponse(text=_SUMMARY, backend="fake"),
    )

    # Track 1: transcript (with evicted cold tool so admitted != baseline, plus pending re-search + fresh pending)
    agent1, store1, thread1, params1, prompt1, recovery1 = _recovery_case(
        tmp_path / "t1",
        ("cold_a", "keep"),
        padding_words=180_000,
        sizes={"cold_a": 220_000, "keep": 300, "pending_old": 200_000, "pending_new": 200_000},
        pending=("pending_old",),
        observation=(1_000, 1_200),
    )
    thread1 = store1.threads.update_atomic(
        thread1.thread_id,
        lambda t: replace(t, metadata={**t.metadata, "pinned_tool_names": ["keep"]}),
    )
    recovery1.source = replace(recovery1.source, thread=thread1)
    recovery1.host_state = thread1
    snap1 = _attach_deferrable_search_registry(
        agent1,
        {"cold_a": 220_000, "keep": 300, "pending_old": 200_000, "pending_new": 200_000},
        deferred=frozenset({"cold_a", "pending_old", "pending_new"}),
    )
    from agent_py_agent.agent.prompting_parts.builder import PromptBuildRequest, ToolSections

    params1 = replace(params1, tool_runtime_snapshot=snap1)
    prompt1 = recovery1.render(agent1, params1, PromptBuildRequest(
        user_prompt=params1.user_prompt, memories=[], inject=["# Conversation Context\n旧会话"], prompt_files=[],
        system_prompt_override=None, context_scope="default", workspace_context_override="",
        tools=ToolSections(native_tool_use=True), clock_context_override="", stable_sections=None,
    ))
    agent1.config.tool_discovery_cache_pin_enabled = True
    orig_write1 = compact.write_compact_checkpoint

    def inject_t1(*args, **kwargs):
        res = orig_write1(*args, **kwargs)
        persist_discovered_tools(
            agent1,
            SimpleNamespace(task_attributes={"conversation_thread_id": thread1.thread_id}),
            {"tool": "tool_search", "tool_result_envelope": {"tool_search": {"loaded_tool_names": ["pending_old", "pending_new"]}}},
        )
        return res

    monkeypatch.setattr(compact, "write_compact_checkpoint", inject_t1)
    new_params1, new_prompt1 = recovery1.select(agent1, params1, prompt1)
    t1_after = store1.threads.load(thread1.thread_id)
    assert recovery1.committed and t1_after.compact_generation == 1
    assert t1_after.loaded_tool_names == ("keep",)
    assert [t["name"] for t in project_tool_loop_request(recovery1.resolved_input).tools] == ["tool_search", "keep"]
    assert preflight_context_pressure_response(SimpleNamespace(agent=agent1, params=new_params1, prompt=new_prompt1)) is None
    assert set(t1_after.metadata[PENDING_DISCOVERED_TOOLS_KEY]) == {"pending_old", "pending_new"}
    assert t1_after.metadata["discovered_tool_history"][-2:] == ["pending_old", "pending_new"]

    # Track 2: active_turn
    case2 = carried_case
    case2.agent.config.tool_discovery_cache_pin_enabled = True
    case2.thread = case2.store.threads.update_atomic(
        case2.thread.thread_id,
        lambda t: replace(
            t,
            loaded_tool_names=("cold_a", "keep"),
            metadata={
                **t.metadata,
                "discovered_tool_history": ["cold_a", "keep", "pending_old"],
                "pinned_tool_names": ["keep"],
                PENDING_DISCOVERED_TOOLS_KEY: ["pending_old"],
            },
        ),
    )
    from agent_py_agent.agent.tooling.models import ToolModelHints, ToolModelSpec
    from agent_py_agent.tests.test_103k_compact_valve import _search_capable_registry

    specs2 = [
        ToolModelSpec("cold_a", "ca", {"type": "object", "properties": {}},
                      hints=ToolModelHints(category="deferred", default_deferred=True, deferred_summary="ca")),
        ToolModelSpec("keep", "k", {"type": "object", "properties": {}}, hints=ToolModelHints(category="core")),
        ToolModelSpec("pending_old", "po", {"type": "object", "properties": {}},
                      hints=ToolModelHints(category="deferred", default_deferred=True, deferred_summary="po")),
        ToolModelSpec("pending_new", "pn", {"type": "object", "properties": {}},
                      hints=ToolModelHints(category="deferred", default_deferred=True, deferred_summary="pn")),
    ]
    reg2, snap2, _ = _search_capable_registry(specs2)
    case2.agent.tools = reg2
    case2.agent._tool_runtime_snapshot = lambda: snap2
    policy2 = runtime_compact_policy(case2.agent, thread=case2.thread)
    orig_live_ckpt = live_tool_compact.write_live_tool_compact_checkpoint

    def inject_active_pending(*args, **kwargs):
        res = orig_live_ckpt(*args, **kwargs)
        persist_discovered_tools(
            case2.agent,
            SimpleNamespace(task_attributes={"conversation_thread_id": case2.thread.thread_id}),
            {"tool": "tool_search", "tool_result_envelope": {"tool_search": {"loaded_tool_names": ["pending_old", "pending_new"]}}},
        )
        return res

    monkeypatch.setattr(live_tool_compact, "write_live_tool_compact_checkpoint", inject_active_pending)

    def active_proj(_s, _r, _g, *, active_loaded_tool_names=None):
        toks = (
            policy2.recovery_target_tokens + 2_000
            if active_loaded_tool_names is None or "cold_a" in active_loaded_tool_names
            else policy2.recovery_target_tokens - 2_000
        )
        return ConversationCompactProjection(
            toks,
            object(),
            effective_loaded_tool_names_applied=active_loaded_tool_names is not None,
            admitted_loaded_tool_names=active_loaded_tool_names,
        )

    res2 = _active_compact(case2, request_projector=active_proj, projected_tokens_before=policy2.trigger_tokens + 5_000)
    assert res2.compacted and res2.thread.compact_generation == 1
    assert res2.thread.loaded_tool_names == ("keep",)
    assert set(res2.thread.metadata[PENDING_DISCOVERED_TOOLS_KEY]) == {"pending_old", "pending_new"}
    assert res2.thread.metadata["discovered_tool_history"][-2:] == ["pending_old", "pending_new"]

    # Track 3: live direct commit
    agent3, store3, thread3, _snap3, _specs3 = _agent_and_thread(
        tmp_path / "t3", ("a", "b"), {"a": 200, "b": 200}, pins=("b",), pending=("pending_old",),
    )
    agent3.config.tool_discovery_cache_pin_enabled = True
    policy3 = runtime_compact_policy(agent3, thread=thread3)
    fp3 = runtime_tool_surface_fingerprint(agent3, thread=thread3)
    state3 = freeze_compact_tool_state(thread3, runtime_surface_fingerprint=fp3)
    ref_old = {"run_id": "r3", "attempt_id": "a3", "turn_id": "t3", "call_id": "c-old"}
    ref_keep = {"run_id": "r3", "attempt_id": "a3", "turn_id": "t3", "call_id": "c-keep"}

    def after_ckpt_live():
        persist_discovered_tools(
            agent3,
            SimpleNamespace(task_attributes={"conversation_thread_id": thread3.thread_id}),
            {"tool": "tool_search", "tool_result_envelope": {"tool_search": {"loaded_tool_names": ["pending_old", "pending_new"]}}},
        )

    res3 = commit_live_tool_compact(
        agent3,
        LiveToolCompactBinding(store=store3, thread=thread3),
        LiveToolCompactCommitRequest(
            summary="live summary",
            source_tool_call_ids=("c-old",),
            retained_tool_call_ids=("c-keep",),
            projected_tokens_before=40_000,
            projected_tokens_after=20_000,
            policy=policy3,
            request_id="req-live-conc",
            attempt_id="att-live-conc",
            source_tool_refs=(ref_old,),
            retained_tool_refs=(ref_keep,),
            kept_loaded_tool_names=("a", "b"),
            expected_tool_state=state3,
            current_runtime_surface_fingerprint=fp3,
            after_checkpoint=after_ckpt_live,
        ),
    )
    assert res3.compact_generation == 1
    assert res3.loaded_tool_names == ("a", "b")
    assert set(res3.metadata[PENDING_DISCOVERED_TOOLS_KEY]) == {"pending_old", "pending_new"}
    assert res3.metadata["discovered_tool_history"][-2:] == ["pending_old", "pending_new"]

    # Track 4: native
    agent4, store4, thread4, _s4, _sp4 = _agent_and_thread(
        tmp_path / "t4",
        ("cold_extra", "keep"),
        {"cold_extra": 160_000, "keep": 300, "pending_old": 200_000, "pending_new": 200_000},
        pins=("keep",),
        pending=("pending_old",),
    )
    agent4.config.tool_discovery_cache_pin_enabled = True
    snap4 = _attach_deferrable_search_registry(
        agent4,
        {"cold_extra": 160_000, "keep": 300, "pending_old": 200_000, "pending_new": 200_000},
        deferred=frozenset({"cold_extra", "pending_old", "pending_new"}),
    )
    prompt4 = "继续。" + ("p " * 150_000)
    params4 = _make_native_turn_params(agent4, thread4, snap4, prompt4, loaded=("cold_extra", "keep"))
    before4 = model_visible_context_snapshot(agent4, params4, prompt4)
    cal4 = CompactRequestCalibration(
        before4.raw_estimated_tokens, before4.raw_estimated_tokens, before4.context_surface_fingerprint, 0,
        CALIBRATION_SCOPE_CURRENT_RUN,
    )
    policy4 = runtime_compact_policy(agent4, thread=thread4)
    _patch_native_side_effects(monkeypatch, before4.raw_estimated_tokens)
    plan4 = _make_native_plan(agent4, store4, thread4, params4, prompt4, policy4, cal4, before4.raw_estimated_tokens + 5_000)

    def inject_native_pending(*args, **kwargs):
        res = orig_live_ckpt(*args, **kwargs)
        persist_discovered_tools(
            agent4,
            SimpleNamespace(task_attributes={"conversation_thread_id": thread4.thread_id}),
            {"tool": "tool_search", "tool_result_envelope": {"tool_search": {"loaded_tool_names": ["pending_old", "pending_new"]}}},
        )
        return res

    monkeypatch.setattr(live_tool_compact, "write_live_tool_compact_checkpoint", inject_native_pending)
    assert service._apply_native_compact_plan(
        agent4,
        params4,
        lambda: calibrated_compact_request_tokens(
            model_visible_context_snapshot(agent4, params4, prompt4).raw_estimated_tokens, cal4,
        ),
        plan4,
    ) == 1
    t4_after = store4.threads.load(thread4.thread_id)
    assert t4_after.compact_generation == 1
    assert t4_after.loaded_tool_names == ("keep",)
    assert params4.loaded_tool_names == {"keep"}
    assert preflight_context_pressure_response(SimpleNamespace(agent=agent4, params=params4, prompt=prompt4)) is None
    assert set(t4_after.metadata[PENDING_DISCOVERED_TOOLS_KEY]) == {"pending_old", "pending_new"}
    assert t4_after.metadata["discovered_tool_history"][-2:] == ["pending_old", "pending_new"]


# ---------------------------------------------------------------------------------------------------------------
# 3. 并发暴露新增（admittable vs unadmittable）与 pin/顺序变更：锁外重规划、拒绝静默追加、不合法则不推进代次
# ---------------------------------------------------------------------------------------------------------------


def test_concurrent_exposed_addition_replans_outside_lock_or_refuses_cleanly(tmp_path, monkeypatch, carried_case):  # noqa: F811
    monkeypatch.setattr(
        compact_request_budget,
        "generate_auxiliary_model_response",
        lambda _request: ModelResponse(text=_SUMMARY, backend="fake"),
    )

    # Track 1 (transcript): admittable concurrent native=True addition replans outside lock & commits exact table
    agent1, store1, thread1, _s1, _sp1 = _agent_and_thread(
        tmp_path / "tr_add",
        ("keep",),
        {"keep": 200, "concurrent_small": 200, "concurrent_giant": 250_000},
        pins=("keep",),
    )
    _append_messages(store1, thread1.thread_id)
    policy1 = runtime_compact_policy(agent1, thread=thread1)
    lock_depth = {"inside_cas": False}
    projector_saw_lock: list[bool] = []
    projected_tables: list[tuple[str, ...] | None] = []
    injected1 = False
    orig_cas1 = store1.threads.update_compact_state

    def cas_wrapper1(*args, **kwargs):
        nonlocal injected1
        if not injected1:
            injected1 = True
            assert record_session_discovered_tools(
                agent1, ("concurrent_small",),
                params=SimpleNamespace(task_attributes={"conversation_thread_id": thread1.thread_id}),
                native=True,
            )
        lock_depth["inside_cas"] = True
        try:
            return orig_cas1(*args, **kwargs)
        finally:
            lock_depth["inside_cas"] = False

    monkeypatch.setattr(store1.threads, "update_compact_state", cas_wrapper1)

    def proj1(view):
        projector_saw_lock.append(lock_depth["inside_cas"])
        if not view.is_candidate:
            return ConversationCompactProjection(policy1.trigger_tokens + 10_000, object())
        projected_tables.append(view.active_loaded_tool_names)
        return ConversationCompactProjection(
            policy1.recovery_target_tokens - 5_000,
            object(),
            effective_loaded_tool_names_applied=view.active_loaded_tool_names is not None,
            admitted_loaded_tool_names=view.active_loaded_tool_names,
        )

    res1 = prepare_conversation_context(
        agent1,
        store1,
        store1.threads.load(thread1.thread_id),
        options=ConversationCompactOptions(
            force=True,
            request_projector=proj1,
            provider_surface=ConversationCompactProviderSurface("prefix", None, "sys"),
        ),
    )
    assert res1.compacted and res1.thread.compact_generation == 1
    assert not any(projector_saw_lock)
    assert projected_tables[-1] == ("keep", "concurrent_small")
    assert res1.thread.loaded_tool_names == ("keep", "concurrent_small")

    # Track 1 (transcript): unadmittable concurrent native=True addition keeps generation=0 & head unchanged
    agent1b, store1b, thread1b, _s1b, _sp1b = _agent_and_thread(
        tmp_path / "tr_refuse",
        ("keep",),
        {"keep": 200, "concurrent_giant": 250_000},
        pins=("keep",),
    )
    _append_messages(store1b, thread1b.thread_id)
    policy1b = runtime_compact_policy(agent1b, thread=thread1b)
    injected1b = False
    orig_cas1b = store1b.threads.update_compact_state

    def cas_wrapper1b(*args, **kwargs):
        nonlocal injected1b
        if not injected1b:
            injected1b = True
            assert record_session_discovered_tools(
                agent1b, ("concurrent_giant",),
                params=SimpleNamespace(task_attributes={"conversation_thread_id": thread1b.thread_id}),
                native=True,
            )
        return orig_cas1b(*args, **kwargs)

    monkeypatch.setattr(store1b.threads, "update_compact_state", cas_wrapper1b)

    def proj1b(view):
        if not view.is_candidate:
            return ConversationCompactProjection(policy1b.trigger_tokens + 10_000, object())
        tables = view.active_loaded_tool_names or ("keep",)
        toks = policy1b.trigger_tokens + 5_000 if "concurrent_giant" in tables else policy1b.recovery_target_tokens - 5_000
        return ConversationCompactProjection(
            toks,
            object(),
            effective_loaded_tool_names_applied=view.active_loaded_tool_names is not None,
            admitted_loaded_tool_names=view.active_loaded_tool_names,
        )

    with pytest.raises(ConversationCompactError) as err1b:
        prepare_conversation_context(
            agent1b,
            store1b,
            store1b.threads.load(thread1b.thread_id),
            options=ConversationCompactOptions(
                force=True,
                request_projector=proj1b,
                provider_surface=ConversationCompactProviderSurface("prefix", None, "sys"),
            ),
        )
    assert err1b.value.code == "COMPACT_CANDIDATE_TOO_LARGE"
    after1b = store1b.threads.load(thread1b.thread_id)
    assert after1b.compact_generation == 0
    assert after1b.compacted_through_message_id == ""

    # Track 2 (active_turn): concurrent native=True addition MUST be re-measured with active_loaded_tool_names on replan!
    #   (Unadmittable addition refuses cleanly instead of falsely committing stale baseline measurement.)
    case2 = carried_case
    case2.thread = case2.store.threads.update_atomic(
        case2.thread.thread_id,
        lambda t: replace(
            t,
            loaded_tool_names=("keep",),
            metadata={**t.metadata, "discovered_tool_history": ["keep"], "pinned_tool_names": ["keep"]},
        ),
    )
    policy2 = runtime_compact_policy(case2.agent, thread=case2.thread)
    injected2 = False
    orig_cas2 = case2.store.threads.update_compact_state
    active_seen: list[tuple[str, ...] | None] = []

    def cas_wrapper2(*args, **kwargs):
        nonlocal injected2
        if not injected2:
            injected2 = True
            assert record_session_discovered_tools(
                case2.agent, ("concurrent_giant",),
                params=SimpleNamespace(task_attributes={"conversation_thread_id": case2.thread.thread_id}),
                native=True,
            )
        return orig_cas2(*args, **kwargs)

    monkeypatch.setattr(case2.store.threads, "update_compact_state", cas_wrapper2)

    def proj2(_s, _r, _g, *, active_loaded_tool_names=None):
        active_seen.append(tuple(active_loaded_tool_names) if active_loaded_tool_names is not None else None)
        if active_loaded_tool_names is not None and "concurrent_giant" in active_loaded_tool_names:
            toks = policy2.trigger_tokens + 5_000
        else:
            toks = policy2.recovery_target_tokens - 2_000
        return ConversationCompactProjection(
            toks,
            object(),
            effective_loaded_tool_names_applied=active_loaded_tool_names is not None,
            admitted_loaded_tool_names=active_loaded_tool_names,
        )

    with pytest.raises(ConversationCompactError) as err2:
        _active_compact(case2, request_projector=proj2, projected_tokens_before=policy2.trigger_tokens + 5_000)
    assert err2.value.code == "COMPACT_CANDIDATE_TOO_LARGE"
    assert ("keep", "concurrent_giant") in active_seen
    after2 = case2.store.threads.load(case2.thread.thread_id)
    assert after2.compact_generation == 0

    # Track 3 (live): direct commit_live_tool_compact with kept_loaded_tool_names (even without explicit expected_tool_state)
    #   must reject concurrent native=True exposed addition rather than silently appending or overwriting!
    agent3, store3, thread3, _s3, _sp3 = _agent_and_thread(tmp_path / "live_refuse", ("keep",), {"keep": 200, "extra": 200})
    policy3 = runtime_compact_policy(agent3, thread=thread3)
    ref_old = {"run_id": "r", "attempt_id": "a", "turn_id": "t", "call_id": "c-old"}
    with pytest.raises(CompactToolStateConflictError) as err3:
        commit_live_tool_compact(
            agent3,
            LiveToolCompactBinding(store=store3, thread=thread3),
            LiveToolCompactCommitRequest(
                summary="live summary",
                source_tool_call_ids=("c-old",),
                retained_tool_call_ids=(),
                projected_tokens_before=40_000,
                projected_tokens_after=20_000,
                policy=policy3,
                request_id="req-live-refuse",
                attempt_id="att-live-refuse",
                source_tool_refs=(ref_old,),
                kept_loaded_tool_names=("keep",),
                after_checkpoint=lambda: record_session_discovered_tools(
                    agent3, ("extra",),
                    params=SimpleNamespace(task_attributes={"conversation_thread_id": thread3.thread_id}),
                    native=True,
                ),
            ),
        )
    assert err3.value.code == "COMPACT_SOURCE_CHANGED"
    assert err3.value.reason == "native_loaded_tools_changed"
    assert store3.threads.load(thread3.thread_id).compact_generation == 0

    # Shared compact_discovered_tools route with allow_concurrent_append=False never appends unmeasured names
    assert store3.threads.load(thread3.thread_id).loaded_tool_names == ("keep", "extra")
    tight = compact_discovered_tools(
        store3.threads.load(thread3.thread_id),
        ("keep",),
        baseline_loaded_tool_names=("keep",),
        allow_concurrent_append=False,
    )
    assert tight["loaded_tool_names"] == ("keep",)

    # Track 4 (native): concurrent native=True heavy addition triggers replan & evicts cold or refuses cleanly
    agent4, store4, thread4, _s4, _sp4 = _agent_and_thread(
        tmp_path / "nat_add",
        ("keep",),
        {"keep": 300, "concurrent_heavy": 180_000},
        pins=("keep",),
    )
    snap4 = _attach_deferrable_search_registry(
        agent4,
        {"keep": 300, "concurrent_heavy": 180_000},
        deferred=frozenset({"concurrent_heavy"}),
    )
    prompt4 = "继续。" + ("p " * 150_000)
    params4 = _make_native_turn_params(agent4, thread4, snap4, prompt4, loaded=("keep",))
    before4 = model_visible_context_snapshot(agent4, params4, prompt4)
    cal4 = CompactRequestCalibration(
        before4.raw_estimated_tokens, before4.raw_estimated_tokens, before4.context_surface_fingerprint, 0,
        CALIBRATION_SCOPE_CURRENT_RUN,
    )
    policy4 = runtime_compact_policy(agent4, thread=thread4)
    _patch_native_side_effects(monkeypatch, before4.raw_estimated_tokens)
    plan4 = _make_native_plan(agent4, store4, thread4, params4, prompt4, policy4, cal4, before4.raw_estimated_tokens + 5_000)
    injected4 = False
    orig_cas4 = store4.threads.update_compact_state

    def cas_wrapper4(*args, **kwargs):
        nonlocal injected4
        if not injected4:
            injected4 = True
            assert record_session_discovered_tools(
                agent4, ("concurrent_heavy",),
                params=SimpleNamespace(task_attributes={"conversation_thread_id": thread4.thread_id}),
                native=True,
            )
        return orig_cas4(*args, **kwargs)

    monkeypatch.setattr(store4.threads, "update_compact_state", cas_wrapper4)
    # concurrent_heavy is deferrable and unpinned, so replan evicts it and commits ("keep",)
    assert service._apply_native_compact_plan(
        agent4,
        params4,
        lambda: calibrated_compact_request_tokens(
            model_visible_context_snapshot(agent4, params4, prompt4).raw_estimated_tokens, cal4,
        ),
        plan4,
    ) == 1
    t4_after = store4.threads.load(thread4.thread_id)
    assert t4_after.compact_generation == 1
    assert t4_after.loaded_tool_names == ("keep",)

    # Now pin concurrent_heavy during conflict so it cannot be evicted -> native refuses cleanly & keeps generation=0
    agent4b, store4b, thread4b, _s4b, _sp4b = _agent_and_thread(
        tmp_path / "nat_refuse",
        ("keep",),
        {"keep": 300, "concurrent_heavy": 500_000},
        pins=("keep",),
    )
    snap4b = _attach_deferrable_search_registry(
        agent4b,
        {"keep": 300, "concurrent_heavy": 500_000},
        deferred=frozenset({"concurrent_heavy"}),
    )
    params4b = _make_native_turn_params(agent4b, thread4b, snap4b, prompt4, loaded=("keep",))
    before4b = model_visible_context_snapshot(agent4b, params4b, prompt4)
    cal4b = CompactRequestCalibration(
        before4b.raw_estimated_tokens, before4b.raw_estimated_tokens, before4b.context_surface_fingerprint, 0,
        CALIBRATION_SCOPE_CURRENT_RUN,
    )
    policy4b = runtime_compact_policy(agent4b, thread=thread4b)
    plan4b = _make_native_plan(agent4b, store4b, thread4b, params4b, prompt4, policy4b, cal4b, before4b.raw_estimated_tokens + 5_000)
    injected4b = False
    orig_cas4b = store4b.threads.update_compact_state

    def cas_wrapper4b(*args, **kwargs):
        nonlocal injected4b
        if not injected4b:
            injected4b = True
            store4b.threads.update_atomic(
                thread4b.thread_id,
                lambda t: replace(
                    t,
                    loaded_tool_names=("keep", "concurrent_heavy"),
                    metadata={
                        **t.metadata,
                        "discovered_tool_history": ["keep", "concurrent_heavy"],
                        "pinned_tool_names": ["keep", "concurrent_heavy"],
                    },
                ),
            )
        return orig_cas4b(*args, **kwargs)

    monkeypatch.setattr(store4b.threads, "update_compact_state", cas_wrapper4b)
    dropped4b = service._apply_native_compact_plan(
        agent4b,
        params4b,
        lambda: calibrated_compact_request_tokens(
            model_visible_context_snapshot(agent4b, params4b, prompt4).raw_estimated_tokens, cal4b,
        ),
        plan4b,
    )
    assert dropped4b == 0
    assert store4b.threads.load(thread4b.thread_id).compact_generation == 0


def test_pin_and_order_changes_invalidate_and_replan_across_tracks(tmp_path, monkeypatch, carried_case):  # noqa: F811
    monkeypatch.setattr(
        compact_request_budget,
        "generate_auxiliary_model_response",
        lambda _request: ModelResponse(text=_SUMMARY, backend="fake"),
    )

    # Track 1 (transcript): concurrent pin of cold_b switches eviction to cold_a without second LLM call
    from agent_py_agent.agent.tooling.models import ToolModelHints, ToolModelSpec
    from agent_py_agent.tests.test_103k_compact_valve import _search_capable_registry

    specs = [
        ToolModelSpec("cold_a", "ca", {"type": "object", "properties": {}},
                      hints=ToolModelHints(category="deferred", default_deferred=True, deferred_summary="ca")),
        ToolModelSpec("cold_b", "cb", {"type": "object", "properties": {}},
                      hints=ToolModelHints(category="deferred", default_deferred=True, deferred_summary="cb")),
    ]
    agent1, store1, thread1, _s1, _sp1 = _agent_and_thread(tmp_path / "pin_tr", ("cold_a", "cold_b"), {"cold_a": 200, "cold_b": 200})
    reg1, snap1, _ = _search_capable_registry(specs)
    agent1.tools = reg1
    agent1._tool_runtime_snapshot = lambda: snap1
    _append_messages(store1, thread1.thread_id)
    policy1 = runtime_compact_policy(agent1, thread=thread1)
    llm_calls1 = 0

    def summarize1(_req):
        nonlocal llm_calls1
        llm_calls1 += 1
        return ModelResponse(text=_SUMMARY, backend="fake")

    monkeypatch.setattr(compact_request_budget, "generate_auxiliary_model_response", summarize1)
    pinned_once1 = False
    orig_cas1 = store1.threads.update_compact_state

    def cas_pin1(*args, **kwargs):
        nonlocal pinned_once1
        if not pinned_once1:
            pinned_once1 = True
            store1.threads.update_atomic(
                thread1.thread_id,
                lambda t: replace(t, metadata={**t.metadata, "pinned_tool_names": ["cold_b"]}),
            )
        return orig_cas1(*args, **kwargs)

    monkeypatch.setattr(store1.threads, "update_compact_state", cas_pin1)

    def proj1(view):
        if not view.is_candidate:
            return ConversationCompactProjection(policy1.trigger_tokens + 10_000, object())
        tables = view.active_loaded_tool_names or ("cold_a", "cold_b")
        toks = policy1.recovery_target_tokens + 5_000 if len(tables) >= 2 else policy1.recovery_target_tokens - 5_000
        return ConversationCompactProjection(
            toks,
            object(),
            effective_loaded_tool_names_applied=view.active_loaded_tool_names is not None,
            admitted_loaded_tool_names=view.active_loaded_tool_names,
        )

    res1 = prepare_conversation_context(
        agent1,
        store1,
        store1.threads.load(thread1.thread_id),
        options=ConversationCompactOptions(
            force=True,
            request_projector=proj1,
            provider_surface=ConversationCompactProviderSurface("prefix", None, "sys"),
        ),
    )
    assert res1.compacted and llm_calls1 == 1
    assert res1.thread.compact_generation == 1
    assert res1.thread.loaded_tool_names == ("cold_b",)

    # Track 2 (active_turn): concurrent order/revision rediscovery of cold_a makes cold_b colder -> replan evicts cold_b
    case2 = carried_case
    reg2, snap2, _ = _search_capable_registry(specs)
    case2.agent.tools = reg2
    case2.agent._tool_runtime_snapshot = lambda: snap2
    case2.thread = case2.store.threads.update_atomic(
        case2.thread.thread_id,
        lambda t: replace(
            t,
            loaded_tool_names=("cold_a", "cold_b"),
            metadata={
                **t.metadata,
                "discovered_tool_history": ["cold_a", "cold_b"],
                "discovered_tool_revisions": {"cold_a": 1, "cold_b": 2},
            },
        ),
    )
    policy2 = runtime_compact_policy(case2.agent, thread=case2.thread)
    reordered2 = False
    orig_cas2 = case2.store.threads.update_compact_state

    def cas_reorder2(*args, **kwargs):
        nonlocal reordered2
        if not reordered2:
            reordered2 = True
            # Rediscover cold_a (moves cold_a after cold_b and bumps its revision -> cold_b becomes coldest)
            assert record_session_discovered_tools(
                case2.agent, ("cold_a",),
                params=SimpleNamespace(task_attributes={"conversation_thread_id": case2.thread.thread_id}),
                native=False,
            )
        return orig_cas2(*args, **kwargs)

    monkeypatch.setattr(case2.store.threads, "update_compact_state", cas_reorder2)

    def proj2(_s, _r, _g, *, active_loaded_tool_names=None):
        tables = active_loaded_tool_names or ("cold_a", "cold_b")
        toks = policy2.recovery_target_tokens + 5_000 if len(tables) >= 2 else policy2.recovery_target_tokens - 5_000
        return ConversationCompactProjection(
            toks,
            object(),
            effective_loaded_tool_names_applied=active_loaded_tool_names is not None,
            admitted_loaded_tool_names=active_loaded_tool_names,
        )

    res2 = _active_compact(case2, request_projector=proj2, projected_tokens_before=policy2.trigger_tokens + 5_000)
    assert res2.compacted and res2.thread.compact_generation == 1
    assert res2.thread.loaded_tool_names == ("cold_a",)
    assert res2.thread.metadata["discovered_tool_history"] == ["cold_b", "cold_a"]

    # Track 3 (live): relevant rediscovery or pin change rejects CAS cleanly with generation=0
    agent3, store3, thread3, _s3, _sp3 = _agent_and_thread(tmp_path / "pin_live", ("cold_a", "cold_b"), {"cold_a": 200, "cold_b": 200})
    policy3 = runtime_compact_policy(agent3, thread=thread3)
    fp3 = runtime_tool_surface_fingerprint(agent3, thread=thread3)
    state3 = freeze_compact_tool_state(thread3, runtime_surface_fingerprint=fp3)
    ref_old = {"run_id": "r3", "attempt_id": "a3", "turn_id": "t3", "call_id": "c-old"}
    with pytest.raises(CompactToolStateConflictError) as err3:
        commit_live_tool_compact(
            agent3,
            LiveToolCompactBinding(store=store3, thread=thread3),
            LiveToolCompactCommitRequest(
                summary="live summary",
                source_tool_call_ids=("c-old",),
                retained_tool_call_ids=(),
                projected_tokens_before=40_000,
                projected_tokens_after=20_000,
                policy=policy3,
                request_id="req-live-pin",
                attempt_id="att-live-pin",
                source_tool_refs=(ref_old,),
                kept_loaded_tool_names=("cold_a",),
                expected_tool_state=state3,
                current_runtime_surface_fingerprint=fp3,
                after_checkpoint=lambda: store3.threads.update_atomic(
                    thread3.thread_id,
                    lambda t: replace(t, metadata={**t.metadata, "pinned_tool_names": ["cold_b"]}),
                ),
            ),
        )
    assert err3.value.reason == "pinned_tools_changed"
    assert store3.threads.load(thread3.thread_id).compact_generation == 0

    # Track 4 (native): concurrent pin of cold_b forces replan to evict cold_a instead of cold_b
    agent4, store4, thread4, _s4, _sp4 = _agent_and_thread(
        tmp_path / "pin_nat", ("cold_a", "cold_b"), {"cold_a": 160_000, "cold_b": 160_000},
    )
    snap4 = _attach_deferrable_search_registry(
        agent4, {"cold_a": 160_000, "cold_b": 160_000}, deferred=frozenset({"cold_a", "cold_b"}),
    )
    prompt4 = "继续。" + ("p " * 150_000)
    params4 = _make_native_turn_params(agent4, thread4, snap4, prompt4, loaded=("cold_a", "cold_b"))
    before4 = model_visible_context_snapshot(agent4, params4, prompt4)
    cal4 = CompactRequestCalibration(
        before4.raw_estimated_tokens, before4.raw_estimated_tokens, before4.context_surface_fingerprint, 0,
        CALIBRATION_SCOPE_CURRENT_RUN,
    )
    policy4 = runtime_compact_policy(agent4, thread=thread4)
    _patch_native_side_effects(monkeypatch, before4.raw_estimated_tokens)
    plan4 = _make_native_plan(agent4, store4, thread4, params4, prompt4, policy4, cal4, before4.raw_estimated_tokens + 5_000)
    pinned4 = False
    orig_cas4 = store4.threads.update_compact_state

    def cas_pin4(*args, **kwargs):
        nonlocal pinned4
        if not pinned4:
            pinned4 = True
            store4.threads.update_atomic(
                thread4.thread_id,
                lambda t: replace(t, metadata={**t.metadata, "pinned_tool_names": ["cold_a"]}),
            )
        return orig_cas4(*args, **kwargs)

    monkeypatch.setattr(store4.threads, "update_compact_state", cas_pin4)
    assert service._apply_native_compact_plan(
        agent4,
        params4,
        lambda: calibrated_compact_request_tokens(
            model_visible_context_snapshot(agent4, params4, prompt4).raw_estimated_tokens, cal4,
        ),
        plan4,
    ) == 1
    t4_after = store4.threads.load(thread4.thread_id)
    assert t4_after.compact_generation == 1
    assert t4_after.loaded_tool_names == ("cold_a",)
    assert params4.loaded_tool_names == {"cold_a"}
