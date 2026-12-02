# LLM: #208 决策 3 回归（P1-COMPACT-R3-01 根治）：Compact 不再按 schema 体积删减或重排工具表；transcript（含请求前恢复）、
#   active-turn、live 与 native 四条压缩轨对“实际最终有序请求”按发送同一校准做唯一准入。提交的代次其下一请求不超过发送
#   上限；目标不可达时保留低于上限的合法原表候选，否则在 CAS 前拒收、不推进代次。不发真实模型请求，注册表为本地替身。
# 模块用途: 钉住 R3 两条复现（按数量选择跨校准拐点、native 候选介于目标与触发线）、准入裁决矩阵与块 1 工具表跨代稳定。
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core import _tool_loop_service as service
from agent_py_agent.agent.agent_core._runtime_params import ToolLoopExecuteParams
from agent_py_agent.agent.agent_core.compact_request_recovery import (
    CompactRecoveryMaterial,
    PreparedCompactRecovery,
    project_recovery_compact_context,
    replace_recovery_history,
)
from agent_py_agent.agent.agent_core.model.context_pressure import (
    model_visible_context_snapshot,
    preflight_context_pressure_response,
    record_provider_context_observation,
)
from agent_py_agent.agent.agent_core.runtime.context_compactor import runtime_compact_policy
from agent_py_agent.agent.agent_core.tool_request_projection import project_tool_loop_request
from agent_py_agent.agent.backends.base import ModelResponse
from agent_py_agent.agent.backends.tool_schema import tool_model_specs_to_anthropic_tools
from agent_py_agent.agent.conversation import compact_request_budget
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
from agent_py_agent.agent.conversation.compact_projection import (
    ConversationCompactProjection,
    ConversationCompactSource,
)
from agent_py_agent.agent.conversation.compact_provider_surface import (
    ConversationCompactProviderSurface,
)
from agent_py_agent.agent.conversation.compact_scope import THREAD_COMPACT_SCOPE
from agent_py_agent.agent.conversation.compact_summary_view import (
    AppliedCompactContext,
    resolve_compact_summary_view,
)
from agent_py_agent.agent.conversation.models import ConversationHistorySeed
from agent_py_agent.agent.conversation.native_history import provider_history_messages_from_rows
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.prompting_parts.builder import (
    PromptBuilder,
    PromptBuildRequest,
    ToolSections,
)
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.tooling.models import ToolModelSpec
from agent_py_agent.agent.tooling.runtime_contracts import (
    ProviderToolCapability,
    ToolProtocolSnapshot,
)
from agent_py_agent.tests.test_active_turn_compact_projection import _compact as _active_compact
from agent_py_agent.tests.test_active_turn_compact_projection import (
    carried_case,  # noqa: F401 (pytest fixture)
)

# R3 复现的生产形状：204,800 窗口、发送触发/输入上限 163,840、恢复目标 122,880。
_WINDOW, _CEILING, _TARGET = 204_800, 163_840, 122_880
_SUMMARY = "保留关键上下文并压缩历史。"


# 函数用途: 本地工具注册表替身：按给定描述体积构造原生 schema，按加载名渲染，不授予任何权限。
def _registry(sizes: dict[str, int]):
    specs = {name: ToolModelSpec(name, "h" * size, {"type": "object", "properties": {}}) for name, size in sizes.items()}

    # 函数用途: 按本轮加载名返回模型可见的工具 schema（顺序跟加载名）。
    def model_visible_specs(*, allowed_tools=None, loaded_tool_names=None, runtime_snapshot=None):
        selected = loaded_tool_names if loaded_tool_names is not None else tuple(specs)
        return [specs[name] for name in selected if name in specs]

    snapshot = SimpleNamespace(
        available_tool_names=frozenset(specs), loaded_tool_names=(), specs=tuple(specs.values()),
        runtime=lambda name: SimpleNamespace(model_spec=specs[name]) if name in specs else None,
    )
    return SimpleNamespace(model_visible_specs=model_visible_specs, runtime_snapshot=lambda: snapshot), snapshot, specs


# 函数用途: 建一个带给定已加载工具与发现史的真实线程，及一份按 R3 窗口配置的本地代理替身；pending 为缓存钉住期
#   已发现、尚未进原生表的名字（进发现史与待并入键）。
def _agent_and_thread(tmp_path, names, sizes, *, pins=(), system_padding_words=0, pending=()):
    store = ConversationStore(tmp_path / "store")
    thread = store.threads.get_or_create({"canonical_user_id": "local/s208", "channel": "test",
                                         "channel_conversation_id": "s208", "channel_user_id": "local/s208"})
    extra = {"pending_discovered_tools": list(pending)} if pending else {}
    thread = store.threads.update_atomic(thread.thread_id, lambda current: replace(
        current, loaded_tool_names=tuple(names), metadata={
            **current.metadata, "discovered_tool_history": [*names, *pending], "pinned_tool_names": list(pins),
            **extra}))
    registry, snapshot, specs = _registry(sizes)
    config = AgentConfig(auto_save_memory=True, model_context_window_tokens=_WINDOW, memory_compact_remote_enabled=False,
                         system_prompt="BASE_SYSTEM " + ("s " * system_padding_words))
    agent = SimpleNamespace(
        conversation_store=store, tools=registry, home_paths=SimpleNamespace(owner_compact_dir=tmp_path / "compact"),
        backend=SimpleNamespace(name="fake", model_name="fake-model", max_tokens=0, reasoning_control="none"),
        prompts=PromptBuilder(config, tmp_path), config=config,
    )
    return agent, store, thread, snapshot, specs


# 函数用途: 计算一张工具表渲染成原生 schema 后的字节指纹（块 1 工具表是否逐字节相同）。
def _tool_table_digest(specs, names) -> str:
    rendered = tool_model_specs_to_anthropic_tools([specs[name] for name in names])
    return hashlib.sha256(json.dumps(rendered, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


# ---------------------------------------------------------------------------------------------------------------
# 准入裁决矩阵（四轨共用的唯一裁决）
# ---------------------------------------------------------------------------------------------------------------

# 函数用途: ARCH_103K 策略更新：工具表健康时原样保留完整原生表（不按选择表重投也不促销待并入）；
#   仅越线且存在冷可延迟候选时逐一卸载并按完整请求重测，跨校准拐点仍回保原表，无法计量拒用。
def test_admission_rule_prefers_selection_then_legal_original_table():
    from agent_py_agent.agent.conversation.tool_discovery import admit_compact_tool_table

    base, sel = ("a", "b"), ("b",)
    calls = []

    # 函数用途: 记录计量调用并按表返回预设计量。
    def measure_with(value):
        def measure(names):
            calls.append(names)
            return value
        return measure

    same = admit_compact_tool_table(base, base, baseline_tokens=90, baseline_projection="p0", target_tokens=100,
                                    measure=measure_with((1, "p1")))
    assert (same.tokens, same.loaded_tool_names, same.kept_loaded_tool_names, same.projection) == (90, base, None, "p0")
    assert calls == []
    # 健康区间即使传入不同的 legacy sel 也必须原样保表且零重投。
    healthy = admit_compact_tool_table(sel, base, baseline_tokens=90, baseline_projection="p0", target_tokens=100,
                                       measure=measure_with((1, "p1")), input_ceiling_tokens=120, cold_tool_names=("a",))
    assert (healthy.tokens, healthy.loaded_tool_names, healthy.kept_loaded_tool_names, healthy.projection) == (90, base, base, "p0")
    assert calls == []
    # 越线且标出冷工具 ("a",) 时，卸载 "a" 降到目标以下采用 ("b",)。
    fits = admit_compact_tool_table(sel, base, baseline_tokens=150, baseline_projection="p0", target_tokens=100,
                                    measure=measure_with((99, "p1")), cold_tool_names=("a",))
    assert (fits.tokens, fits.loaded_tool_names, fits.kept_loaded_tool_names, fits.projection) == (99, sel, None, "p1")
    # R3-A 形状：删名跨过校准拐点后反而更大，原表达标 -> 保留原表。
    crossing = admit_compact_tool_table(sel, base, baseline_tokens=96, baseline_projection="p0", target_tokens=100,
                                        measure=measure_with((198, "p1")), cold_tool_names=("a",))
    assert (crossing.tokens, crossing.loaded_tool_names, crossing.kept_loaded_tool_names) == (96, base, base)
    unknown = admit_compact_tool_table(sel, base, baseline_tokens=150, baseline_projection="p0", target_tokens=100,
                                       measure=measure_with(None), cold_tool_names=("a",))
    assert (unknown.tokens, unknown.kept_loaded_tool_names, unknown.projection) == (150, base, "p0")
    smaller = admit_compact_tool_table(sel, base, baseline_tokens=150, baseline_projection="p0", target_tokens=100,
                                       measure=measure_with((140, "p1")), cold_tool_names=("a",))
    assert (smaller.tokens, smaller.loaded_tool_names) == (140, sel)
    larger = admit_compact_tool_table(sel, base, baseline_tokens=150, baseline_projection="p0", target_tokens=100,
                                      measure=measure_with((160, "p1")), cold_tool_names=("a",))
    assert (larger.tokens, larger.kept_loaded_tool_names) == (150, base)


# ---------------------------------------------------------------------------------------------------------------
# R3-A：请求前恢复（transcript 轨）+ current_run 观测 400,000/100,000 + 33 个 30,000 字符工具
# ---------------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class _HostState:
    compact_generation: int
    summary: str
    compact_context: object


# 函数用途: 搭建与 Astra-1 复现同形的真实请求前恢复：真实 store/checkpoint/投影/采用/发送预检，只替换摘要模型与注册表。
#   sizes/pending/observation 缺省即 R3 形状（每个工具 30,000 字符、无待并入、current_run 观测 400,000 -> 100,000）。
def _recovery_case(tmp_path, names, *, padding_words, sizes=None, pending=(), observation=(400_000, 100_000)):
    sizes = dict.fromkeys(names, 30_000) if sizes is None else sizes
    agent, store, thread, snapshot, _specs = _agent_and_thread(tmp_path, names, sizes,
                                                              system_padding_words=padding_words, pending=pending)
    for index in range(4):
        store.messages.append({"thread_id": thread.thread_id, "role": "user" if index % 2 == 0 else "assistant",
                               "content": f"history turn {index} " + ("m " * 60_000), "message_id": f"cur-msg-{index}"})
    thread = store.threads.load(thread.thread_id)
    pending, _errors = store.messages.after_compact_report(thread)
    pending = tuple(pending)
    policy = runtime_compact_policy(agent, thread=thread)
    assert (policy.trigger_tokens, policy.recovery_target_tokens) == (_CEILING, _TARGET)
    prompt_text = "继续完成当前阶段任务。" + ("u " * 3_000)
    applied = AppliedCompactContext(thread_id=thread.thread_id, scope=THREAD_COMPACT_SCOPE,
                                    view=resolve_compact_summary_view(agent, thread, THREAD_COMPACT_SCOPE))
    history = provider_history_messages_from_rows(pending)
    params = ToolLoopExecuteParams(
        user_prompt=prompt_text, memories=[], runtime_injections=["# Conversation Context\n旧会话"], prompt_files=[],
        tool_catalog_section="", tool_recommendations_section="", tool_context=[], effective_on_chunk=None,
        allowed_tools=None, write_boundary=None, task_attributes={"conversation_thread_id": thread.thread_id},
        request_id="req-cur-1", run_id="run-cur-1", task_id="", one_shot_tool_calls=set(), executed_tools=[],
        archive_tool_calls=[], compact_context=applied, loaded_tool_names=set(names),
        live_archive_state={"loaded_tool_order": tuple(names)}, tool_runtime_snapshot=snapshot,
        tool_protocol_snapshot=ToolProtocolSnapshot(
            "run-cur-1", "native", ProviderToolCapability("fake", "local://fake", "fake-model", False, True, "test")),
        provider_history_messages=list(history),
        conversation_history_seed=ConversationHistorySeed(messages=history, compact_summary="", compact_generation=0),
    )

    # 函数用途: 原请求视图原样投影；候选视图把摘要与保留尾部替换进同一冻结请求后投影。
    def project_candidate(current, frozen, view):
        if not view.is_candidate:
            return CompactRecoveryMaterial(_HostState(thread.compact_generation, thread.summary, applied), current,
                                           frozen, project_tool_loop_request(frozen))
        context = project_recovery_compact_context(applied, view)
        seed = ConversationHistorySeed(messages=provider_history_messages_from_rows(view.messages),
                                       compact_summary=view.summary, compact_generation=view.compact_generation)
        new_params, prepared = replace_recovery_history(
            current, frozen, history_seed=seed, injection_index=0,
            injection=f"# Conversation Context\n{view.summary}", compact_context=context)
        return CompactRecoveryMaterial(_HostState(view.compact_generation, view.summary, context), new_params,
                                       prepared, project_tool_loop_request(prepared))

    source = ConversationCompactSource(thread=thread, messages=pending, policy=policy, recent_operation_evidence={},
                                       compact_context=applied)
    recovery = PreparedCompactRecovery(agent=agent, source=source, host_state=thread,
                                       matches_request=lambda p: p.request_id == "req-cur-1",
                                       project_candidate=project_candidate, force=True, trigger_source="preflight")
    prompt = recovery.render(agent, params, PromptBuildRequest(
        user_prompt=prompt_text, memories=[], inject=["# Conversation Context\n旧会话"], prompt_files=[],
        system_prompt_override=None, context_scope="default", workspace_context_override="",
        tools=ToolSections(native_tool_use=True), clock_context_override="", stable_sections=None))
    assert prompt is not None
    initial = model_visible_context_snapshot(agent, replace(params, live_archive_state=dict(params.live_archive_state)),
                                             prompt)
    assert record_provider_context_observation(agent, params, raw_estimated_tokens=observation[0],
                                               context_surface_fingerprint=initial.context_surface_fingerprint,
                                               response=SimpleNamespace(usage={"input_tokens": observation[1]}))
    assert params.live_archive_state["_provider_context_observation"]["_calibration_scope"] == "current_run"
    thread = store.threads.load(thread.thread_id)
    recovery.source = replace(source, thread=thread)
    recovery.host_state = thread
    return agent, store, thread, params, prompt, recovery


# 函数用途: R3-A：按数量选择删掉 1 个工具会跨过 current_run 拐点使下一请求 ~198K > 163,840；准入按最终请求计量后保留
#   合法原表，提交代次的下一请求通过真实发送预检，工具表逐字节不变（基线代码提交 32 项表、预检拒绝）。
def test_r3_count_selection_crossing_calibration_knee_never_commits_overflowing_next_request(tmp_path, monkeypatch):
    monkeypatch.setattr(compact_request_budget, "generate_auxiliary_model_response",
                        lambda _request: ModelResponse(text=_SUMMARY, backend="fake"))
    names = tuple(f"sample_read_{index:02d}" for index in range(33))
    agent, store, thread, params, prompt, recovery = _recovery_case(tmp_path, names, padding_words=109_000)
    from agent_py_agent.agent.agent_core.tool_request_capture import capture_tool_loop_request

    before = project_tool_loop_request(capture_tool_loop_request(agent, params, recovery.prompt_input))
    new_params, new_prompt = recovery.select(agent, params, prompt)
    committed = store.threads.load(thread.thread_id)
    assert recovery.committed and committed.compact_generation == 1
    snap = model_visible_context_snapshot(agent, new_params, new_prompt)
    assert snap.current_tokens < _CEILING
    assert preflight_context_pressure_response(SimpleNamespace(agent=agent, params=new_params, prompt=new_prompt)) is None
    assert committed.loaded_tool_names == names
    after = project_tool_loop_request(recovery.resolved_input)
    assert [tool["name"] for tool in after.tools] == [tool["name"] for tool in before.tools]
    assert json.dumps(after.tools, sort_keys=True) == json.dumps(before.tools, sort_keys=True)


# ---------------------------------------------------------------------------------------------------------------
# R3-B：native 轨，候选介于恢复目标与触发线之间，移除未用重工具会跨过拐点
# ---------------------------------------------------------------------------------------------------------------

# 函数用途: 搭一个真实 native 回合：heavy（未用、可删）与 keep（钉住）两个工具，系统提示把原始计量垫到 40 万级。
def _native_case(tmp_path):
    names = ("heavy", "keep")
    agent, store, thread, snapshot, _specs = _agent_and_thread(
        tmp_path, names, {"heavy": 96_000, "keep": 40}, pins=("keep",))
    # 渲染后的完整提示即 native 计量的固定前缀；垫到 40 万级原始 token，使删去 heavy 会跨过 current_run 拐点。
    prompt = "继续执行。" + ("p " * 560_000)
    params = ToolLoopExecuteParams(
        user_prompt=prompt, memories=[], runtime_injections=[], prompt_files=[], tool_catalog_section="",
        tool_recommendations_section="", tool_context=[], effective_on_chunk=None, allowed_tools=None,
        write_boundary=None, task_attributes={"conversation_thread_id": thread.thread_id}, request_id="req-nat",
        run_id="run-nat", task_id="", one_shot_tool_calls=set(), executed_tools=[], archive_tool_calls=[],
        loaded_tool_names={"heavy", "keep"}, live_archive_state={"loaded_tool_order": names},
        tool_runtime_snapshot=snapshot, tool_protocol_snapshot=ToolProtocolSnapshot(
            "run-nat", "native", ProviderToolCapability("fake", "local://fake", "fake-model", False, True, "test")),
        conversation_history_seed=ConversationHistorySeed(messages=(), compact_summary="", compact_generation=0),
    )
    return agent, store, thread, params, prompt


# 函数用途: R3-B：候选按原表计量介于恢复目标与触发线之间；基线提交按体积删去 heavy，跨过拐点使下一请求 ~2x 超上限。
#   根治后工具表不按体积删减，真实 CAS 提交原表，提交后的下一请求即准入计量，通过真实发送预检。
def test_r3_native_candidate_between_target_and_trigger_commits_unchanged_table(tmp_path, monkeypatch):
    from agent_py_agent.agent.conversation.live_tool_compact import LiveToolCompactBinding

    agent, store, thread, params, prompt = _native_case(tmp_path)
    full = model_visible_context_snapshot(agent, params, prompt)
    without_heavy = model_visible_context_snapshot(
        agent, replace(params, loaded_tool_names={"keep"}, live_archive_state={"loaded_tool_order": ("keep",)}),
        prompt)
    raw, heavy_weight = full.raw_estimated_tokens, full.raw_estimated_tokens - without_heavy.raw_estimated_tokens
    # current_run 观测：拐点在 raw-23,000，候选校准值=provider+23,000 刚高于恢复目标；去掉 heavy 落到拐点之下按一半折算。
    observed_raw, provider = raw - 23_000, _TARGET + 1_000 - 23_000
    assert heavy_weight > 23_000 and (raw - heavy_weight) // 2 > _CEILING
    assert record_provider_context_observation(agent, params, raw_estimated_tokens=observed_raw,
                                               context_surface_fingerprint=full.context_surface_fingerprint,
                                               response=SimpleNamespace(usage={"input_tokens": provider}))
    calibration = CompactRequestCalibration(observed_raw, provider, full.context_surface_fingerprint, 0,
                                            CALIBRATION_SCOPE_CURRENT_RUN)
    candidate = calibrated_compact_request_tokens(raw, calibration)
    assert _TARGET < candidate < _CEILING
    assert calibrated_compact_request_tokens(raw - heavy_weight, calibration) > _CEILING
    policy = runtime_compact_policy(agent, thread=thread)
    monkeypatch.setattr(service, "reduce_native_compact_candidate",
                        lambda *_a, **_k: SimpleNamespace(dropped_pairs=1, after_tokens=candidate))
    monkeypatch.setattr(service, "_native_tool_result_count", lambda *_a: 0)
    monkeypatch.setattr(service, "_publish_native_ir_compaction", lambda *_a, **_k: None)
    monkeypatch.setattr(service, "_emit_native_compact_progress", lambda *_a, **_k: None)
    monkeypatch.setattr(service, "_emit_native_compact_failed", lambda *_a, **_k: None)
    monkeypatch.setattr(service, "_native_compact_progress_values", lambda *_a, **_k: {})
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

    dropped = service._apply_native_compact_plan(agent, params, estimator, plan)
    committed = store.threads.load(thread.thread_id)
    assert dropped == 1 and committed.compact_generation == 1
    assert committed.loaded_tool_names == ("heavy", "keep")
    assert params.loaded_tool_names == {"heavy", "keep"}
    assert model_visible_context_snapshot(agent, params, prompt).current_tokens < _CEILING
    assert preflight_context_pressure_response(SimpleNamespace(agent=agent, params=params, prompt=prompt)) is None


# 函数用途: native 轨提交后方法补带的预算按准入计量与采用前候选中较大者扣除：准入的工具表（并入待并入发现）计量更大时，
#   补带不能借用这部分余量把下一请求推过触发线。真实原生压缩、检查点、CAS 与方法补带；只把准入计量抬高 1,000。
def test_native_method_carry_budget_uses_the_admitted_measurement(tmp_path, monkeypatch):
    from agent_py_agent.agent.capability import method_carry
    from agent_py_agent.tests.test_conversation_method_native_compact import _native_carry_fixture

    fixture, _thread = _native_carry_fixture(tmp_path, monkeypatch, True)
    caps, seen = [], {}
    original_carry, original_admit = method_carry.prepare_conversation_method_carry, service._native_admitted_tool_table

    # 函数用途: 记录方法补带收到的预算上限，再交给原入口。
    def carry_spy(agent_, params_, *, budget_cap=None):
        caps.append(budget_cap)
        return original_carry(agent_, params_, budget_cap=budget_cap)

    # 函数用途: 原准入照常裁决工具表，只把准入计量抬高 1,000（模拟并入待并入发现后的选择表更大）。
    def admitted(agent_, params_, plan_, after_tokens):
        tokens, kept = original_admit(agent_, params_, plan_, after_tokens)
        seen.update(after=after_tokens, admitted=max(tokens, after_tokens) + 1_000, trigger=plan_.trigger_tokens)
        return seen["admitted"], kept

    monkeypatch.setattr(method_carry, "prepare_conversation_method_carry", carry_spy)
    monkeypatch.setattr(service, "_native_admitted_tool_table", admitted)
    service.build_tool_loop_prompt(fixture.agent, fixture.params)
    assert seen and seen["admitted"] < seen["trigger"]
    assert seen["trigger"] - seen["admitted"] in caps
    assert seen["trigger"] - seen["after"] not in caps


# ---------------------------------------------------------------------------------------------------------------
# active-turn 轨：已暴露表（33 项）原样保留；原表越线则 CAS 前拒收、不推进代次，绝不删工具过门
# ---------------------------------------------------------------------------------------------------------------

# 函数用途: 写 33 个已加载工具（超过默认 32 项容量、无待并入发现）的活动回合线程，并返回记录所收工具表的投影器。
def _active_case_with_tools(case, *, tokens):
    names = tuple(f"n{index:02d}" for index in range(33))
    case.thread = case.store.threads.update_atomic(case.thread.thread_id, lambda current: replace(
        current, loaded_tool_names=names,
        metadata={**current.metadata, "discovered_tool_history": list(names)}))
    seen = []

    # 函数用途: 宿主投影器替身：任何工具表都报告同一完整请求计量，并记录收到的工具表。
    def projector(summary, retained, generation, *, active_loaded_tool_names=None):
        seen.append(active_loaded_tool_names)
        return ConversationCompactProjection(tokens, object(),
                                             effective_loaded_tool_names_applied=active_loaded_tool_names is not None)

    return names, projector, seen


# 函数用途: active-turn：原表越线 -> CAS 前拒收、代次与工具表不变；原表合法 -> 33 项表原样提交，从不改表重测。
def test_active_turn_admission_rejects_before_cas_or_keeps_exposed_table(carried_case):  # noqa: F811
    case = carried_case
    policy = runtime_compact_policy(case.agent, thread=case.thread)
    from agent_py_agent.agent.conversation.compact import _compact_request_input_ceiling

    ceiling = _compact_request_input_ceiling(case.agent, policy)
    names, over, _seen = _active_case_with_tools(case, tokens=ceiling)
    with pytest.raises(ConversationCompactError) as caught:
        _active_compact(case, request_projector=over)
    assert caught.value.code == "COMPACT_CANDIDATE_TOO_LARGE"
    current = case.store.threads.require(case.thread.thread_id)
    assert current.compact_generation == 0 and current.loaded_tool_names == names
    case.thread = current
    _names, legal, seen = _active_case_with_tools(case, tokens=1)
    result = _active_compact(case, request_projector=legal)
    assert result.compacted and result.thread.compact_generation == 1
    assert result.thread.loaded_tool_names == names
    assert seen and all(table is None for table in seen)


# ---------------------------------------------------------------------------------------------------------------
# 块 1 工具表跨代稳定：两次 Compact（无发现变化、无撤权）工具表逐字节相同
# ---------------------------------------------------------------------------------------------------------------

# 函数用途: 跑一次带宿主投影器替身的 transcript Compact：原请求越线，候选按给定计量报告（任何工具表同值）。
def _transcript_generation(agent, store, thread, generation, candidate_tokens, ceiling):
    for index in range(4):
        store.messages.append({"thread_id": thread.thread_id, "role": "user" if index % 2 == 0 else "assistant",
                               "content": f"gen {generation} turn {index} " + "w " * 200,
                               "message_id": f"g{generation}-m{index}"})

    # 函数用途: 宿主投影器替身：原请求报告越线，候选报告给定计量并声明已按工具表重算。
    def projector(view):
        if not view.is_candidate:
            return ConversationCompactProjection(ceiling + 10_000, material=object())
        return ConversationCompactProjection(candidate_tokens, material=object(),
                                             effective_loaded_tool_names_applied=view.active_loaded_tool_names is not None)

    return prepare_conversation_context(agent, store, store.threads.load(thread.thread_id),
                                        options=ConversationCompactOptions(
                                            force=True, request_projector=projector,
                                            provider_surface=ConversationCompactProviderSurface(
                                                "稳定前缀", None, "摘要系统")))


# 函数用途: 2 项（含超重工具）与 33 项已暴露表，候选装得下目标或仅低于上限，两代 Compact 后有序工具表逐字节不变。
@pytest.mark.parametrize("band", ["fits_target", "legal_above_target"])
@pytest.mark.parametrize("count", [2, 33])
def test_tool_table_byte_identical_across_two_compact_generations_without_revocation(tmp_path, monkeypatch, band,
                                                                                     count):
    monkeypatch.setattr(compact_request_budget, "generate_auxiliary_model_response",
                        lambda _request: ModelResponse(text=_SUMMARY, backend="fake"))
    names = ("heavy", "keep") if count == 2 else tuple(f"sample_read_{index:02d}" for index in range(count))
    sizes = {"heavy": 120_000, "keep": 40} if count == 2 else dict.fromkeys(names, 300)
    agent, store, thread, _snapshot, specs = _agent_and_thread(tmp_path, names, sizes)
    policy = runtime_compact_policy(agent, thread=thread)
    from agent_py_agent.agent.conversation.compact import _compact_request_input_ceiling

    ceiling = _compact_request_input_ceiling(agent, policy)
    candidate = (policy.recovery_target_tokens - 1_000 if band == "fits_target"
                 else (policy.recovery_target_tokens + ceiling) // 2)
    assert candidate < ceiling
    digests = [_tool_table_digest(specs, store.threads.load(thread.thread_id).loaded_tool_names)]
    for generation in (1, 2):
        result = _transcript_generation(agent, store, thread, generation, candidate, ceiling)
        assert result.compacted and result.thread.compact_generation == generation
        assert result.thread.loaded_tool_names == names
        digests.append(_tool_table_digest(specs, result.thread.loaded_tool_names))
    assert len(set(digests)) == 1


# 函数用途: 缓存钉住期真正待并入的发现在 Compact 这一受控边界并入，只用剩余容量（32 项上限），已暴露表内容与顺序不变；
#   未并入的仍待并入，下一代没有新发现时工具表不再变化。
def test_pending_discovery_merges_at_boundary_within_cap_and_exposed_table_stays(tmp_path, monkeypatch):
    from agent_py_agent.agent.conversation.tool_discovery import (
        PENDING_DISCOVERED_TOOLS_KEY,
        record_session_discovered_tools,
    )

    monkeypatch.setattr(compact_request_budget, "generate_auxiliary_model_response",
                        lambda _request: ModelResponse(text=_SUMMARY, backend="fake"))
    exposed = tuple(f"sample_read_{index:02d}" for index in range(30))
    discovered = ("late_a", "late_b", "late_c")
    agent, store, thread, _snapshot, specs = _agent_and_thread(tmp_path, exposed,
                                                               dict.fromkeys((*exposed, *discovered), 300))
    params = SimpleNamespace(task_attributes={"conversation_thread_id": thread.thread_id})
    assert record_session_discovered_tools(agent, discovered, params=params, native=False)
    pinned = store.threads.load(thread.thread_id)
    assert pinned.loaded_tool_names == exposed
    assert pinned.metadata[PENDING_DISCOVERED_TOOLS_KEY] == list(discovered)
    policy = runtime_compact_policy(agent, thread=thread)
    from agent_py_agent.agent.conversation.compact import _compact_request_input_ceiling

    # ARCH_103K 策略更新：健康区间（<= recovery_target_tokens 且 < input_ceiling）必须原样保留原生 Block-1 完整工具表，
    #   即使存在待并入发现也不强行促销进原生表，从而零代价保住 Block-1 KV 前缀缓存。
    ceiling = _compact_request_input_ceiling(agent, policy)
    first = _transcript_generation(agent, store, thread, 1, policy.recovery_target_tokens - 1_000, ceiling)
    assert first.thread.loaded_tool_names == exposed
    assert first.thread.metadata[PENDING_DISCOVERED_TOOLS_KEY] == list(discovered)
    second = _transcript_generation(agent, store, thread, 2, policy.recovery_target_tokens - 1_000, ceiling)
    assert second.thread.loaded_tool_names == exposed
    assert second.thread.metadata[PENDING_DISCOVERED_TOOLS_KEY] == list(discovered)
    assert _tool_table_digest(specs, second.thread.loaded_tool_names) == _tool_table_digest(
        specs, first.thread.loaded_tool_names)


# 函数用途: ARCH_103K 策略更新：健康压缩零重投保原表；摘要期间并发记录的纯待并入发现不会冲突阻断，且完整保留在
#   pending_discovered_tools 中，不在健康压缩时促销进 Block-1 原生工具表。
def test_pending_discovery_recorded_during_summary_waits_for_next_measured_boundary(tmp_path, monkeypatch):
    from agent_py_agent.agent.conversation.tool_discovery import (
        PENDING_DISCOVERED_TOOLS_KEY,
        record_session_discovered_tools,
    )

    exposed = tuple(f"sample_read_{index:02d}" for index in range(30))
    agent, store, thread, _snapshot, _specs = _agent_and_thread(
        tmp_path, exposed, dict.fromkeys((*exposed, "early", "late"), 300))
    params = SimpleNamespace(task_attributes={"conversation_thread_id": thread.thread_id})
    assert record_session_discovered_tools(agent, ("early",), params=params, native=False)
    calls = []

    # 函数用途: 摘要替身：第一次摘要期间并发记录一个新的纯待并入发现，再交回固定摘要。
    def summarize(_request):
        if not calls:
            assert record_session_discovered_tools(agent, ("late",), params=params, native=False)
        calls.append(1)
        return ModelResponse(text=_SUMMARY, backend="fake")

    monkeypatch.setattr(compact_request_budget, "generate_auxiliary_model_response", summarize)
    measured = []
    policy = runtime_compact_policy(agent, thread=thread)
    from agent_py_agent.agent.conversation.compact import _compact_request_input_ceiling

    ceiling = _compact_request_input_ceiling(agent, policy)
    target_fit = policy.recovery_target_tokens - 1_000
    for generation in (1, 2):
        for index in range(4):
            store.messages.append({"thread_id": thread.thread_id, "role": "user" if index % 2 == 0 else "assistant",
                                   "content": f"gen {generation} turn {index} " + "w " * 200,
                                   "message_id": f"g{generation}-m{index}"})

        # 函数用途: 宿主投影器替身：原请求报告越线，候选报告装得下目标。
        def projector(view):
            if not view.is_candidate:
                return ConversationCompactProjection(ceiling + 10_000, material=object())
            if view.active_loaded_tool_names is not None:
                measured.append(tuple(view.active_loaded_tool_names))
            return ConversationCompactProjection(
                target_fit, material=object(),
                effective_loaded_tool_names_applied=view.active_loaded_tool_names is not None,
                admitted_loaded_tool_names=view.active_loaded_tool_names)

        result = prepare_conversation_context(agent, store, store.threads.load(thread.thread_id),
                                              options=ConversationCompactOptions(
                                                  force=True, request_projector=projector,
                                                  provider_surface=ConversationCompactProviderSurface(
                                                      "稳定前缀", None, "摘要系统")))
        assert result.compacted and result.thread.compact_generation == generation
        assert result.thread.loaded_tool_names == exposed
        assert measured == []
    assert store.threads.load(thread.thread_id).metadata[PENDING_DISCOVERED_TOOLS_KEY] == ["early", "late"]


# 函数用途: 显式撤权仍移除工具：Compact 保留已暴露表后，授权快照撤掉其中一项，下一请求不再渲染它，其余顺序不变。
def test_explicit_permission_revocation_still_removes_tool_after_compact(tmp_path, monkeypatch):
    from agent_py_agent.tests.test_compact_tool_adoption_b1 import (
        _native_turn,
        _rendered_discovered,
        _run_native_plan,
    )

    agent, params = _native_turn(tmp_path, monkeypatch)
    table = ("workflows", "package_build")
    dropped, _published, _estimator = _run_native_plan(monkeypatch, agent, params, baseline=table, committed=table)
    assert dropped == 1 and _rendered_discovered(agent, params) == table
    revoked = replace(params, allowed_tools=set(params.tool_runtime_snapshot.available_tool_names) - {"workflows"})
    assert _rendered_discovered(agent, revoked) == ("package_build",)
