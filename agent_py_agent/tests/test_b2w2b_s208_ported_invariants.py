# LLM: #208 决策 3 删除两份只验退役“按 schema 体积删减工具表”合同的测试文件（test_compact_calibrated_tool_trim.py、
#   test_compact_tool_size_retention.py）后，把其中仍然成立的不变量移植到这里：发送上限拒收与校准后的容量诊断、拒收不推进
#   代次也不动历史与工具表、提交计量即校准后的最终请求、提交改表时运行中请求采用新表并按新表面重锚定观测、桩请求无校准时
#   照常提交、回合内采用不就地改共享容器。真实 Store/checkpoint/CAS；摘要模型与注册表为本地替身，不发真实模型请求。
# 模块用途: 钉住退役工具删减后仍须成立的压缩准入、诊断、采用与重锚定不变量。
from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.model.context_pressure import (
    model_visible_context_snapshot,
    preflight_context_pressure_response,
)
from agent_py_agent.agent.agent_core.tool_request_projection import project_tool_loop_request
from agent_py_agent.agent.backends.base import ModelResponse
from agent_py_agent.agent.conversation import compact_request_budget
from agent_py_agent.agent.conversation.compact import (
    ConversationCompactOptions,
    prepare_conversation_context,
)
from agent_py_agent.agent.conversation.compact_calibration import (
    CALIBRATION_SCOPE_DURABLE_THREAD,
    CompactRequestCalibration,
    calibrated_compact_request_tokens,
)
from agent_py_agent.agent.conversation.compact_guard import ConversationCompactError
from agent_py_agent.agent.conversation.compact_projection import ConversationCompactProjection
from agent_py_agent.agent.conversation.compact_provider_surface import (
    ConversationCompactProviderSurface,
)
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.tests.test_active_turn_compact_projection import _compact as _active_compact
from agent_py_agent.tests.test_active_turn_compact_projection import (
    carried_case,  # noqa: F401 (pytest fixture)
)
from agent_py_agent.tests.test_b2w2b_s208_compact_admission import (
    _CEILING,
    _SUMMARY,
    _TARGET,
    _WINDOW,
    _agent_and_thread,
    _recovery_case,
)

# 原文件同一 1.2x 耐久观测（120,000 -> 144,000）：校准后的计量与诊断都按它折算。
_CAL_12X = CompactRequestCalibration(
    raw_estimated_tokens=120_000, provider_input_tokens=144_000, context_surface_fingerprint="s" * 64,
    compact_generation=0, calibration_scope=CALIBRATION_SCOPE_DURABLE_THREAD,
)
_SURFACE = ConversationCompactProviderSurface("稳定前缀", None, "摘要系统")


# 函数用途: 原 _transcript_env：204.8K 窗口真实线程（heavy、keep 两个已暴露工具，keep 钉住）与 4 条待压缩历史。
def _transcript_env(tmp_path, monkeypatch):
    monkeypatch.setattr(compact_request_budget, "generate_auxiliary_model_response",
                        lambda _request: ModelResponse(text="保留关键上下文摘要。", backend="fake"))
    agent, store, thread, _snapshot, _specs = _agent_and_thread(
        tmp_path, ("heavy", "keep"), {"heavy": 20_000, "keep": 100}, pins=("keep",))
    for index in range(4):
        store.messages.append({"thread_id": thread.thread_id, "role": "user" if index % 2 == 0 else "assistant",
                               "content": f"turn {index} " + "w " * 200, "message_id": f"m-{index}"})
    return agent, store, store.threads.load(thread.thread_id)


# 函数用途: 读出压缩游标之后仍以原文发送的消息身份。
def _pending_ids(store, thread):
    rows, _errors = store.messages.after_compact_report(store.threads.load(thread.thread_id))
    return [row.message_id for row in rows]


# 移植自 test_transcript_repro_204k_12x_pinned_failure_diagnostics_calibrated（及 converge_below_shrink_floor 的
#   transcript 受保护底线段）：候选按校准后超出输入上限时在 CAS 前拒收，容量诊断按同一校准折算，代次、工具表与历史不变。
# 函数用途: 验证 transcript 轨的发送上限拒收与校准后容量诊断。
def test_transcript_over_ceiling_refuses_with_calibrated_capacity_and_keeps_state(tmp_path, monkeypatch):
    agent, store, thread = _transcript_env(tmp_path, monkeypatch)
    before_ids = _pending_ids(store, thread)

    # 函数用途: 宿主投影器替身：固定部分 140,000、原请求 180,000、候选 146,071（原始空间）。
    def projector(view):
        if view.measure_only:
            return ConversationCompactProjection(140_000, ("measure_only",))
        if not view.is_candidate:
            return ConversationCompactProjection(180_000, object())
        return ConversationCompactProjection(146_071, object(),
                                             effective_loaded_tool_names_applied=view.active_loaded_tool_names is not None)

    with pytest.raises(ConversationCompactError) as caught:
        prepare_conversation_context(agent, store, thread, options=ConversationCompactOptions(
            force=True, request_projector=projector, calibration=_CAL_12X, provider_surface=_SURFACE))
    assert caught.value.code == "COMPACT_CANDIDATE_TOO_LARGE"
    capacity = caught.value.capacity
    assert capacity is not None
    assert capacity.candidate_tokens == calibrated_compact_request_tokens(146_071, _CAL_12X)
    assert capacity.fixed_tokens == calibrated_compact_request_tokens(140_000, _CAL_12X)
    assert capacity.input_ceiling_tokens == _CEILING
    persisted = store.threads.load(thread.thread_id)
    assert persisted.compact_generation == 0 and persisted.loaded_tool_names == ("heavy", "keep")
    assert _pending_ids(store, persisted) == before_ids


# 移植自 test_transcript_repro_204k_12x_reprojects_effective_tools_and_commits 的计量部分：提交结果、完成进度与提交
#   记录的计量都是同一校准折算后的最终请求，投影保留原始空间的值；工具表不变。
# 函数用途: 验证 transcript 轨提交计量即校准后的最终请求。
def test_transcript_committed_tokens_are_the_calibrated_final_request(tmp_path, monkeypatch):
    agent, store, thread = _transcript_env(tmp_path, monkeypatch)
    events = []

    # 函数用途: 宿主投影器替身：原请求 180,000，候选 100,000（原始空间，校准后 120,000 装得下恢复目标）。
    def projector(view):
        if not view.is_candidate:
            return ConversationCompactProjection(180_000, object())
        return ConversationCompactProjection(100_000, object(),
                                             effective_loaded_tool_names_applied=view.active_loaded_tool_names is not None)

    result = prepare_conversation_context(agent, store, thread, options=ConversationCompactOptions(
        force=True, request_projector=projector, calibration=_CAL_12X, progress_callback=events.append,
        provider_surface=_SURFACE))
    calibrated = calibrated_compact_request_tokens(100_000, _CAL_12X)
    assert calibrated <= _TARGET
    assert result.compacted and result.thread.compact_generation == 1
    assert result.projected_tokens == calibrated
    assert result.request_projection is not None and result.request_projection.projected_tokens == 100_000
    assert [event for event in events if event["phase"] == "completed"][0]["after_tokens"] == calibrated
    assert result.thread.loaded_tool_names == ("heavy", "keep")


# 移植自 test_active_turn_204k_12x_reprojects_and_commits_with_consistent_diagnostics 的计量部分：active-turn 轨提交的
#   after 计量是同一校准折算后的最终请求，投影保留原始空间的值；工具表不变。
# 函数用途: 验证 active-turn 轨提交计量即校准后的最终请求。
def test_active_turn_committed_tokens_are_the_calibrated_final_request(carried_case):  # noqa: F811
    case = carried_case
    case.agent.config = AgentConfig(auto_save_memory=True, model_context_window_tokens=_WINDOW,
                                    memory_compact_remote_enabled=False)
    case.agent.backend = SimpleNamespace(name="fake", model_name="fake", max_tokens=0)
    case.thread = case.store.threads.update_atomic(case.thread.thread_id, lambda current: replace(
        current, loaded_tool_names=("heavy", "keep"), metadata={
            **current.metadata, "discovered_tool_history": ["heavy", "keep"], "pinned_tool_names": ["keep"]}))

    # 函数用途: 活动回合投影器替身：候选 100,000（原始空间）；声明已按工具表重算时同值。
    def project(summary, retained, generation, *, active_loaded_tool_names=None):
        return ConversationCompactProjection(100_000, object(),
                                             effective_loaded_tool_names_applied=active_loaded_tool_names is not None)

    result = _active_compact(case, request_projector=project, projected_tokens_before=180_000, calibration=_CAL_12X)
    assert result.compacted and result.thread.loaded_tool_names == ("heavy", "keep")
    assert result.projected_tokens_after == calibrated_compact_request_tokens(100_000, _CAL_12X)
    assert result.request_projection is not None and result.request_projection.projected_tokens == 100_000


# 移植自 test_real_recovery_and_send_preflight_under_204k_current_run_below_shrink_floor 的受保护底线段：真实请求前恢复里
#   保留原表的候选仍超出输入上限时拒收（不再删工具），代次、工具表与压缩游标后的历史都不变。
# 函数用途: 验证真实请求前恢复的发送上限拒收不推进代次。
def test_real_recovery_over_ceiling_refuses_before_cas_and_keeps_history(tmp_path, monkeypatch):
    monkeypatch.setattr(compact_request_budget, "generate_auxiliary_model_response",
                        lambda _request: ModelResponse(text=_SUMMARY, backend="fake"))
    names = ("heavy", "keep")
    agent, store, thread, params, prompt, recovery = _recovery_case(
        tmp_path, names, padding_words=0, sizes={"heavy": 1_000_000, "keep": 300}, observation=(1_000, 1_200))
    before_ids = _pending_ids(store, thread)
    with pytest.raises(ConversationCompactError) as caught:
        recovery.select(agent, params, prompt)
    cause = caught.value.__cause__ if isinstance(caught.value.__cause__, ConversationCompactError) else caught.value
    assert cause.code == "COMPACT_CANDIDATE_TOO_LARGE"
    persisted = store.threads.load(thread.thread_id)
    assert persisted.compact_generation == 0 and persisted.loaded_tool_names == names
    assert _pending_ids(store, persisted) == before_ids


def _attach_deferrable_search_registry(agent, sizes: dict[str, int], *, deferred: frozenset[str]):
    from agent_py_agent.agent.tooling.models import ToolModelHints, ToolModelSpec

    search_spec = ToolModelSpec(
        "tool_search",
        "search tools",
        {"type": "object", "properties": {"action": {"type": "string", "enum": ["search", "load"]}}},
    )
    specs = {
        name: ToolModelSpec(
            name,
            "h" * size,
            {"type": "object", "properties": {}},
            hints=(
                ToolModelHints(category="deferred", default_deferred=True, deferred_summary="cold tool")
                if name in deferred else ToolModelHints(category="core")
            ),
        )
        for name, size in sizes.items()
    }
    specs["tool_search"] = search_spec
    runtimes = {
        name: SimpleNamespace(
            model_spec=spec,
            availability=SimpleNamespace(available=True),
            exposure=SimpleNamespace(model_visible=True),
        )
        for name, spec in specs.items()
    }

    def model_visible_specs(*, allowed_tools=None, loaded_tool_names=None, runtime_snapshot=None):
        del allowed_tools, runtime_snapshot
        loaded = set(loaded_tool_names or ())
        out = [specs["tool_search"]]
        seen = {"tool_search"}
        for name in loaded_tool_names or ():
            if name in specs and name not in seen:
                out.append(specs[name])
                seen.add(name)
        for name, spec in specs.items():
            if name not in seen and name not in deferred:
                out.append(spec)
                seen.add(name)
        return [s for s in out if (s.name not in deferred) or (s.name in loaded)]

    snapshot = SimpleNamespace(
        available_tool_names=frozenset(specs),
        loaded_tool_names=(),
        specs=tuple(specs.values()),
        runtimes=tuple(runtimes.values()),
        preloaded_tool_names=(),
        surface_eager_names=frozenset({"tool_search"}),
        presentation_deferred_names=frozenset(deferred),
        allowed_tools=None,
        runtime=lambda name: runtimes.get(name),
    )
    agent.tools = SimpleNamespace(
        model_visible_specs=model_visible_specs,
        runtime_snapshot=lambda: snapshot,
        catalog_deferred_categories=("deferred",),
    )
    return snapshot


# 移植自 test_real_recovery_and_send_preflight_agree_under_204k_12x_tool_trim 与 ..._below_shrink_floor 的采用/重锚定段：
#   ARCH_103K 策略更新：健康区间不促销 pending，只有基线超恢复目标且存在冷可延迟工具时紧急卸载改表；
#   提交改表后，运行中请求采用提交表，发出的投影带摘要与原提示，本轮观测按新表面 fingerprint 重锚定，发送预检通过。
# 函数用途: 验证提交改表时请求前恢复的采用、重锚定与发送预检一致。
def test_real_recovery_adopts_changed_table_and_rebases_observation_on_the_new_surface(tmp_path, monkeypatch):
    monkeypatch.setattr(compact_request_budget, "generate_auxiliary_model_response",
                        lambda _request: ModelResponse(text=_SUMMARY, backend="fake"))
    agent, store, thread, params, prompt, recovery = _recovery_case(
        tmp_path, ("cold_extra", "keep"), padding_words=180_000,
        sizes={"cold_extra": 220_000, "keep": 300, "late": 300}, pending=("late",),
        observation=(1_000, 1_200))
    thread = store.threads.update_atomic(
        thread.thread_id,
        lambda t: replace(t, metadata={**t.metadata, "pinned_tool_names": ["keep"]}),
    )
    recovery.source = replace(recovery.source, thread=thread)
    recovery.host_state = thread
    snapshot = _attach_deferrable_search_registry(
        agent, {"cold_extra": 220_000, "keep": 300, "late": 300}, deferred=frozenset({"cold_extra", "late"}),
    )
    from agent_py_agent.agent.agent_core.model.context_pressure import (
        record_provider_context_observation,
    )
    from agent_py_agent.agent.prompting_parts.builder import PromptBuildRequest, ToolSections

    params = replace(params, tool_runtime_snapshot=snapshot)
    prompt = recovery.render(agent, params, PromptBuildRequest(
        user_prompt=params.user_prompt, memories=[], inject=["# Conversation Context\n旧会话"], prompt_files=[],
        system_prompt_override=None, context_scope="default", workspace_context_override="",
        tools=ToolSections(native_tool_use=True), clock_context_override="", stable_sections=None,
    ))
    initial = model_visible_context_snapshot(agent, replace(params, live_archive_state=dict(params.live_archive_state)), prompt)
    assert initial.current_tokens > _TARGET
    assert record_provider_context_observation(
        agent, params, raw_estimated_tokens=1_000, context_surface_fingerprint=initial.context_surface_fingerprint,
        response=SimpleNamespace(usage={"input_tokens": 1_200}),
    )
    before_fp = params.live_archive_state["_provider_context_observation"]["context_surface_fingerprint"]
    new_params, new_prompt = recovery.select(agent, params, prompt)
    committed = store.threads.load(thread.thread_id)
    assert recovery.committed and committed.compact_generation == 1
    assert committed.loaded_tool_names == ("keep",)
    assert committed.metadata["pending_discovered_tools"] == ["late"]
    assert set(new_params.loaded_tool_names) == {"keep"}
    assert [tool["name"] for tool in recovery.resolved_input.native_tools] == ["tool_search", "keep"]
    outgoing = project_tool_loop_request(recovery.resolved_input)
    assert outgoing.status == "ready" and [tool["name"] for tool in outgoing.tools] == ["tool_search", "keep"]
    assert _SUMMARY in str(outgoing.messages)
    assert "继续完成当前阶段任务。" in str(outgoing.prompt)
    rebased = new_params.live_archive_state["_provider_context_observation"]
    after = model_visible_context_snapshot(agent, new_params, new_prompt)
    assert rebased["context_surface_fingerprint"] == after.context_surface_fingerprint != before_fp
    assert after.current_tokens < _CEILING
    assert preflight_context_pressure_response(SimpleNamespace(agent=agent, params=new_params, prompt=new_prompt)) is None


# 移植自 test_native_compact_204k_12x_remeasures_post_trim_and_rebases_adopted_fingerprint 的采用/重锚定段：
#   ARCH_103K 策略更新：native 轨基线超恢复目标且存在冷可延迟工具时紧急卸载改表；运行中回合采用提交表，
#   本轮观测按采用后新表面的 fingerprint 重锚定，真实发送预检通过，pending 不强行促销。
# 函数用途: 验证 native 轨提交改表时的采用、重锚定与发送预检一致。
def test_native_commit_adopts_changed_table_and_rebases_observation_on_the_new_surface(tmp_path, monkeypatch):
    from agent_py_agent.agent.agent_core import _tool_loop_service as service
    from agent_py_agent.agent.agent_core._runtime_params import ToolLoopExecuteParams
    from agent_py_agent.agent.agent_core.model.context_pressure import (
        record_provider_context_observation,
    )
    from agent_py_agent.agent.agent_core.runtime.context_compactor import runtime_compact_policy
    from agent_py_agent.agent.conversation.compact_calibration import CALIBRATION_SCOPE_CURRENT_RUN
    from agent_py_agent.agent.conversation.live_tool_compact import LiveToolCompactBinding
    from agent_py_agent.agent.conversation.models import ConversationHistorySeed
    from agent_py_agent.agent.tooling.runtime_contracts import (
        ProviderToolCapability,
        ToolProtocolSnapshot,
    )

    agent, store, thread, _snap, _specs = _agent_and_thread(
        tmp_path, ("cold_extra", "keep"), {"cold_extra": 160_000, "keep": 300, "late": 300},
        pins=("keep",), pending=("late",))
    snapshot = _attach_deferrable_search_registry(
        agent, {"cold_extra": 160_000, "keep": 300, "late": 300}, deferred=frozenset({"cold_extra", "late"}),
    )
    prompt = "继续执行。" + ("p " * 150_000)
    params = ToolLoopExecuteParams(
        user_prompt=prompt, memories=[], runtime_injections=[], prompt_files=[], tool_catalog_section="",
        tool_recommendations_section="", tool_context=[], effective_on_chunk=None, allowed_tools=None,
        write_boundary=None, task_attributes={"conversation_thread_id": thread.thread_id}, request_id="req-nat",
        run_id="run-nat", task_id="", one_shot_tool_calls=set(), executed_tools=[], archive_tool_calls=[],
        loaded_tool_names={"cold_extra", "keep"}, live_archive_state={"loaded_tool_order": ("cold_extra", "keep")},
        tool_runtime_snapshot=snapshot, tool_protocol_snapshot=ToolProtocolSnapshot(
            "run-nat", "native", ProviderToolCapability("fake", "local://fake", "fake-model", False, True, "test")),
        conversation_history_seed=ConversationHistorySeed(messages=(), compact_summary="", compact_generation=0),
    )
    before = model_visible_context_snapshot(agent, params, prompt)
    raw = before.raw_estimated_tokens
    assert record_provider_context_observation(agent, params, raw_estimated_tokens=raw,
                                               context_surface_fingerprint=before.context_surface_fingerprint,
                                               response=SimpleNamespace(usage={"input_tokens": raw}))
    calibration = CompactRequestCalibration(raw, raw, before.context_surface_fingerprint, 0,
                                            CALIBRATION_SCOPE_CURRENT_RUN)
    candidate = calibrated_compact_request_tokens(raw, calibration)
    policy = runtime_compact_policy(agent, thread=thread)
    assert policy.recovery_target_tokens < candidate < policy.trigger_tokens
    monkeypatch.setattr(service, "reduce_native_compact_candidate",
                        lambda *_a, **_k: SimpleNamespace(dropped_pairs=1, after_tokens=candidate))
    for name in ("_publish_native_ir_compaction", "_emit_native_compact_progress", "_emit_native_compact_failed"):
        monkeypatch.setattr(service, name, lambda *_a, **_k: None)
    monkeypatch.setattr(service, "_native_compact_progress_values", lambda *_a, **_k: {})
    monkeypatch.setattr(service, "_native_tool_result_count", lambda *_a: 0)
    source_ref = {"run_id": "run-nat", "attempt_id": "att-nat", "turn_id": "turn-nat", "call_id": "call-old"}
    plan = SimpleNamespace(
        semantic_summary="摘要内容", progress_generation=1, progress_operation_id="op-nat",
        progress_source_kind="active_turn", progress_commit_authority="conversation", provider_compaction=None,
        target_tokens=policy.recent_tail_tokens, trigger_tokens=policy.trigger_tokens,
        recovery_target_tokens=policy.recovery_target_tokens, covered_tool_identities=None,
        binding=LiveToolCompactBinding(store=store, thread=thread), policy=policy, calibration=calibration,
        prompt=prompt, before_tokens=candidate + 5_000, before_call_ids=("call-old",), before_tool_refs=(source_ref,),
        forced=False, summary_call=None,
    )

    # 函数用途: 与发送同一口径的校准计量器。
    def estimator() -> int:
        return calibrated_compact_request_tokens(
            model_visible_context_snapshot(agent, params, prompt).raw_estimated_tokens, calibration)

    assert service._apply_native_compact_plan(agent, params, estimator, plan) == 1
    committed = store.threads.load(thread.thread_id)
    assert committed.compact_generation == 1 and committed.loaded_tool_names == ("keep",)
    assert committed.metadata["pending_discovered_tools"] == ["late"]
    assert params.loaded_tool_names == {"keep"}
    rebased = params.live_archive_state["_provider_context_observation"]
    adopted = model_visible_context_snapshot(agent, params, prompt)
    assert rebased["context_surface_fingerprint"] == adopted.context_surface_fingerprint
    assert adopted.context_surface_fingerprint != before.context_surface_fingerprint
    assert adopted.current_tokens < _CEILING
    assert preflight_context_pressure_response(SimpleNamespace(agent=agent, params=params, prompt=prompt)) is None


# 移植自 test_commit_active_turn_compact_tolerates_stub_request_without_calibration（原样）：活动回合提交入口在请求
#   替身不带 calibration 等字段时照常提交一代。
# 函数用途: 验证 active-turn 提交对桩请求的兼容。
def test_commit_active_turn_compact_tolerates_stub_request_without_calibration(tmp_path):
    from agent_py_agent.agent.conversation import active_turn_compact
    from agent_py_agent.agent.conversation.compact_scope import CompactScope
    from agent_py_agent.agent.conversation.live_tool_compact import LiveToolCompactBinding

    store = ConversationStore(tmp_path / "store")
    thread = store.threads.get_or_create({"canonical_user_id": "local/stub", "channel": "test",
                                         "channel_conversation_id": "stub", "channel_user_id": "local/stub"})
    binding = LiveToolCompactBinding(store, thread, CompactScope(kind="turn", turn_id="turn-1"))
    agent = SimpleNamespace(conversation_store=store, home_paths=SimpleNamespace(owner_compact_dir=tmp_path / "compact"),
                            tools=SimpleNamespace(runtime_snapshot=lambda: None), config=AgentConfig(auto_save_memory=True))
    plan = SimpleNamespace(
        binding=binding, source_call_ids=("call-1",),
        source_tool_refs=({"run_id": "run", "attempt_id": "att", "turn_id": "turn-1", "call_id": "call-1"},),
        retained_tool_refs=(), retained_call_ids=(), projected_tokens_before=10, visible_records=(),
        policy=SimpleNamespace(context_window_tokens=100, trigger_percent=90, trigger_tokens=90,
                               recovery_target_tokens=50),
        progress={},
    )
    request = SimpleNamespace(request_id="req", attempt_id="att", compact_context=None, interrupt_check=None,
                              progress_callback=None)
    updated = active_turn_compact._commit_active_turn_compact(agent, plan, request, "summary", 5)
    assert updated.compact_generation == 1


_HISTORY = ("pinned_big", "heavy_old", "heavy_mid", "used_big", "light_a", "light_b")


# 函数用途: 原 _thread：内存线程替身，只带 Compact 选择与采用会读取的字段。
def _thread(loaded=_HISTORY, history=_HISTORY, pins=("pinned_big",)):
    return SimpleNamespace(loaded_tool_names=tuple(loaded), metadata={
        "discovered_tool_history": list(history), "pinned_tool_names": list(pins), "discovered_tool_revisions": {}})


# 移植自 test_compact_tool_size_retention.py::test_in_turn_adoption_only_removes_committed_pruning_and_keeps_turn_tools
#   （原样）：提交改了线程工具表时运行中回合跟随提交表（提交顺序在前），本回合用过与独有的名字保留；提交未改表时材料原样；
#   冻结参数经 replace 交回新材料，不就地改共享容器、快照与授权。
# 函数用途: 验证回合内采用提交表的顺序与不可变性。
def test_in_turn_adoption_follows_committed_table_and_keeps_turn_tools():
    from agent_py_agent.agent.agent_core._runtime_params import ToolLoopExecuteParams
    from agent_py_agent.agent.agent_core.compact_request_recovery import (
        CompactRecoveryMaterial,
        _adopt_committed_tool_pruning,
    )

    source = SimpleNamespace(thread=_thread())
    committed = _thread(loaded=("pinned_big", "light_a", "light_b"))
    snapshot, allowed = object(), ["x"]

    # 函数用途: 构造运行中回合的恢复材料（含本轮预载名 local_only 与归档里已调用的 heavy_mid）。
    def material(container):
        params = ToolLoopExecuteParams(
            user_prompt="", memories=[], runtime_injections=[], prompt_files=[], tool_catalog_section="",
            tool_recommendations_section="", tool_context=[], effective_on_chunk=None, allowed_tools=allowed,
            write_boundary=None, task_attributes=None, request_id="r", run_id="run", task_id="t",
            one_shot_tool_calls=set(), executed_tools=[], archive_tool_calls=[{"tool": "heavy_mid"}],
            tool_runtime_snapshot=snapshot, loaded_tool_names=container([*_HISTORY, "local_only"]),
            live_archive_state={"loaded_tool_order": (*_HISTORY, "local_only")},
        )
        return CompactRecoveryMaterial(host_state=object(), params=params, request_input=None, projection=None)

    for container in (list, set):
        fits = material(container)
        within = SimpleNamespace(thread=source.thread, projected_tokens=110_592)
        assert _adopt_committed_tool_pruning(fits, source, within) is fits
        assert fits.params.live_archive_state["loaded_tool_order"][-1] == "local_only"
        changed = material(container)
        original = changed.params.loaded_tool_names
        adopted = _adopt_committed_tool_pruning(
            changed, source, SimpleNamespace(thread=committed, projected_tokens_after=120_000))
        expected = ("pinned_big", "light_a", "light_b", "heavy_mid", "local_only")
        assert adopted.params.live_archive_state["loaded_tool_order"] == expected
        assert adopted.params.loaded_tool_names == container(expected)
        assert changed.params.loaded_tool_names is original
        assert original == container([*_HISTORY, "local_only"])
        assert adopted.params.allowed_tools is allowed and adopted.params.tool_runtime_snapshot is snapshot
        assert adopted.host_state is changed.host_state
