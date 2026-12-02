# LLM: P1-COMPACT-02 回归套件：204.8k 窗口 + 1.2x 供应商观测校准下，验证工具选择器权重同口径换算、
#   按选定有效工具表重测完整请求再校准（transcript / active-turn / native 三条链路）、容量诊断、CAS 同步与观测重锚定。
# 模块用途: 防止校准后请求总量与原始工具 schema 权重混减导致的误拒（COMPACT_CANDIDATE_TOO_LARGE）与预检分叉。
from __future__ import annotations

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
    projected_model_context_components,
    request_projection_surface_fingerprint,
)
from agent_py_agent.agent.agent_core.native_tool_protocol import resolve_native_tools
from agent_py_agent.agent.agent_core.runtime.context_compactor import runtime_compact_policy
from agent_py_agent.agent.agent_core.tool_request_capture import capture_tool_loop_request
from agent_py_agent.agent.agent_core.tool_request_projection import project_tool_loop_request
from agent_py_agent.agent.backends.base import ModelResponse
from agent_py_agent.agent.conversation import compact as compact_module
from agent_py_agent.agent.conversation import compact_request_budget, tool_discovery
from agent_py_agent.agent.conversation.compact import (
    ConversationCompactOptions,
    prepare_conversation_context,
)
from agent_py_agent.agent.conversation.compact_calibration import (
    CALIBRATION_SCOPE_CURRENT_RUN,
    CALIBRATION_SCOPE_DURABLE_THREAD,
    CALIBRATION_SCOPE_OWNER_RATIO,
    CompactRequestCalibration,
    calibrated_compact_request_tokens,
    max_raw_tokens_for_calibrated_budget,
    raw_over_target_tokens,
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
from agent_py_agent.agent.conversation.tool_discovery import (
    compact_tool_selector,
    tool_schema_tokens,
)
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

# 204.8k 窗口 + 默认 80% 触发 (163,840) / 60% 恢复目标 (122,880) + 1.2x 耐久观测 (120,000 -> 144,000)
_WINDOW = 204_800
_CEILING = 163_840
_TARGET = 122_880
_CAL_12X = CompactRequestCalibration(
    raw_estimated_tokens=120_000,
    provider_input_tokens=144_000,
    context_surface_fingerprint="s" * 64,
    compact_generation=0,
    calibration_scope=CALIBRATION_SCOPE_DURABLE_THREAD,
)
_CAL_07X = CompactRequestCalibration(
    raw_estimated_tokens=10_000,
    provider_input_tokens=7_000,
    context_surface_fingerprint="t" * 64,
    compact_generation=0,
    calibration_scope=CALIBRATION_SCOPE_CURRENT_RUN,
)


def _thread_with_tools(loaded, history=None, pins=()):
    return SimpleNamespace(
        loaded_tool_names=tuple(loaded),
        metadata={
            "discovered_tool_history": list(history if history is not None else loaded),
            "pinned_tool_names": list(pins),
            "discovered_tool_revisions": {},
        },
    )


def _fake_registry(sizes: dict[str, int]):
    specs = {
        name: ToolModelSpec(name, "d" * chars, {"type": "object", "properties": {}})
        for name, chars in sizes.items()
    }
    snapshot = SimpleNamespace(runtime=lambda name: SimpleNamespace(model_spec=specs[name]) if name in specs else None)
    return SimpleNamespace(runtime_snapshot=lambda: snapshot)


@pytest.mark.parametrize(
    "calibration,budget",
    [
        (_CAL_12X, _TARGET),
        (_CAL_12X, _CEILING),
        (_CAL_12X, 0),
        (_CAL_07X, 9_000),
        (_CAL_07X, 5_520),
        (replace(_CAL_07X, calibration_scope=CALIBRATION_SCOPE_OWNER_RATIO), 5_520),
        (replace(_CAL_07X, provider_input_tokens=2_000), 3_000),
        (replace(_CAL_07X, provider_input_tokens=2_000), 1_500),
        (None, 122_880),
    ],
)
def test_max_raw_tokens_for_calibrated_budget_exact_integer_boundary(calibration, budget) -> None:
    raw_limit = max_raw_tokens_for_calibrated_budget(budget, calibration)
    assert calibrated_compact_request_tokens(raw_limit, calibration) <= budget
    assert calibrated_compact_request_tokens(raw_limit + 1, calibration) > budget


def test_tool_selector_uses_consistent_raw_space_under_12x_and_07x_calibration(monkeypatch) -> None:
    # 1.2x 场景：target=122,880 (对应 raw=102,400)，当前 raw=110,000 (calibrated=132,000)。
    # 仅需减 7,600 raw 即可回到目标；若误用校准差值 9,120 与 raw 7,600 比较，会连带误删 extra。
    weights = {"heavy": 7_600, "extra": 2_000, "keep": 500}
    monkeypatch.setattr(
        tool_discovery,
        "tool_schema_tokens",
        lambda _agent, names: {name: weights[name] for name in names if name in weights},
    )
    agent = SimpleNamespace(tools=SimpleNamespace(runtime_snapshot=lambda: None))
    thread = _thread_with_tools(("heavy", "extra", "keep"))

    selector = compact_tool_selector(
        thread, (), agent=agent, projected_tokens=132_000, target_tokens=_TARGET,
        calibration=_CAL_12X, raw_projected_tokens=110_000,
    )
    assert selector(thread) == ("extra", "keep")

    # 1.2x 下再并入护栏：raw=100,000 (calibrated=120,000 < 122,880)，若再并入 2,600 raw (=3,120 calibrated)
    # 会把请求推至 123,120 > 122,880；混减空间(-2,880 + 2,600 = -280)曾误允许并入。
    weights_readd = {"old_heavy": 2_600, "keep": 500}
    monkeypatch.setattr(
        tool_discovery,
        "tool_schema_tokens",
        lambda _agent, names: {name: weights_readd[name] for name in names if name in weights_readd},
    )
    pruned_thread = _thread_with_tools(("keep",), history=("old_heavy", "keep"))
    no_readd = compact_tool_selector(
        pruned_thread, (), agent=agent, projected_tokens=120_000, target_tokens=_TARGET,
        calibration=_CAL_12X, raw_projected_tokens=100_000,
    )
    assert no_readd(pruned_thread) == ("keep",)

    # 0.7x current_run 场景：raw=12,000 (calibrated=9,000)，target=6,300 (raw=9,000)，raw_over=3,000。
    # 仅删 2,800 raw 仍剩 9,200 raw (calibrated=6,440 > 6,300)，必须继续删 next_tool 才回到目标内。
    weights_07 = {"first": 2_800, "second": 500, "keep": 400}
    monkeypatch.setattr(
        tool_discovery,
        "tool_schema_tokens",
        lambda _agent, names: {name: weights_07[name] for name in names if name in weights_07},
    )
    thread_07 = _thread_with_tools(("first", "second", "keep"))
    sel_07 = compact_tool_selector(
        thread_07, (), agent=agent, projected_tokens=9_000, target_tokens=6_300,
        calibration=_CAL_07X, raw_projected_tokens=12_000,
    )
    assert sel_07(thread_07) == ("keep",)
    assert raw_over_target_tokens(
        projected_tokens=9_000, target_tokens=6_300, calibration=_CAL_07X, raw_projected_tokens=12_000,
    ) == 3_000


def _transcript_env(tmp_path, monkeypatch, *, pins=("keep",)):
    monkeypatch.setattr(
        compact_request_budget,
        "generate_auxiliary_model_response",
        lambda _request: ModelResponse(text="保留关键上下文摘要。", backend="fake"),
    )
    store = ConversationStore(tmp_path / "store")
    thread = store.threads.get_or_create(
        {"canonical_user_id": "local/p1", "channel": "test", "channel_conversation_id": "p1", "channel_user_id": "local/p1"}
    )
    thread = store.threads.update_atomic(
        thread.thread_id,
        lambda current: replace(
            current,
            loaded_tool_names=("heavy", "keep"),
            metadata={
                **current.metadata,
                "discovered_tool_history": ["heavy", "keep"],
                "pinned_tool_names": list(pins),
            },
        ),
    )
    agent = SimpleNamespace(
        conversation_store=store,
        tools=_fake_registry({"heavy": 20_000, "keep": 100}),
        home_paths=SimpleNamespace(owner_compact_dir=tmp_path / "compact"),
        backend=SimpleNamespace(name="fake", model_name="fake", max_tokens=0),
        prompts=SimpleNamespace(build=lambda prompt, *_a, **_k: prompt),
        config=AgentConfig(
            auto_save_memory=True,
            model_context_window_tokens=_WINDOW,
            memory_compact_remote_enabled=False,
        ),
    )
    for index in range(4):
        store.messages.append(
            {
                "thread_id": thread.thread_id,
                "role": "user" if index % 2 == 0 else "assistant",
                "content": f"turn {index} " + "w " * 200,
                "message_id": f"m-{index}",
            }
        )
    thread = store.threads.load(thread.thread_id)
    policy = runtime_compact_policy(agent, thread=thread)
    assert (policy.trigger_tokens, policy.recovery_target_tokens) == (_CEILING, _TARGET)
    return agent, store, thread


def test_transcript_repro_204k_12x_reprojects_effective_tools_and_commits(tmp_path, monkeypatch) -> None:
    agent, store, thread = _transcript_env(tmp_path, monkeypatch)
    weights = {"heavy": 10_404, "keep": 200}
    monkeypatch.setattr(
        tool_discovery,
        "tool_schema_tokens",
        lambda _agent, names: {name: weights[name] for name in names if name in weights},
    )
    seen_views = []
    events = []

    # 精确复现：基线候选 raw=146,071 (calibrated=175,286)，删掉 heavy 后实际请求 raw=135,669 (calibrated=162,803 < 163,840)。
    def projector(view):
        seen_views.append((view.is_candidate, view.active_loaded_tool_names))
        if not view.is_candidate:
            return ConversationCompactProjection(180_000, object())
        if view.active_loaded_tool_names == ("keep",):
            return ConversationCompactProjection(
                135_669,
                object(),
                effective_loaded_tool_names_applied=True,
            )
        return ConversationCompactProjection(146_071, object())

    result = prepare_conversation_context(
        agent,
        store,
        thread,
        options=ConversationCompactOptions(
            force=True,
            request_projector=projector,
            calibration=_CAL_12X,
            progress_callback=events.append,
            provider_surface=ConversationCompactProviderSurface("稳定前缀", None, "摘要系统"),
        ),
    )
    assert result.compacted and result.thread.compact_generation == 1
    assert result.thread.loaded_tool_names == ("keep",)
    assert result.projected_tokens == 162_803
    assert result.request_projection is not None and result.request_projection.projected_tokens == 135_669
    assert [e for e in events if e["phase"] == "completed"][0]["after_tokens"] == 162_803
    assert (True, ("keep",)) in seen_views

    # 兼容投影器（不识别 active_loaded_tool_names）也必须先在原始空间扣除工具权重再校准，不能把 raw 减到 calibrated 上。
    agent2, store2, thread2 = _transcript_env(tmp_path / "compat", monkeypatch)
    compat = prepare_conversation_context(
        agent2,
        store2,
        thread2,
        options=ConversationCompactOptions(
            force=True,
            request_projector=lambda view: ConversationCompactProjection(146_071 if view.is_candidate else 180_000, object()),
            calibration=_CAL_12X,
            provider_surface=ConversationCompactProviderSurface("稳定前缀", None, "摘要系统"),
        ),
    )
    assert compat.compacted and compat.thread.loaded_tool_names == ("keep",)


def test_transcript_repro_204k_12x_pinned_failure_diagnostics_calibrated(tmp_path, monkeypatch) -> None:
    agent, store, thread = _transcript_env(tmp_path, monkeypatch, pins=("heavy",))
    weights = {"heavy": 10_404, "keep": 200}
    monkeypatch.setattr(
        tool_discovery,
        "tool_schema_tokens",
        lambda _agent, names: {name: weights[name] for name in names if name in weights},
    )

    def projector(view):
        if view.measure_only:
            return ConversationCompactProjection(140_000, ("measure_only",))
        if not view.is_candidate:
            return ConversationCompactProjection(180_000, object())
        if view.active_loaded_tool_names == ("heavy",):
            return ConversationCompactProjection(145_871, object(), effective_loaded_tool_names_applied=True)
        return ConversationCompactProjection(146_071, object())

    with pytest.raises(ConversationCompactError) as caught:
        prepare_conversation_context(
            agent,
            store,
            thread,
            options=ConversationCompactOptions(
                force=True,
                request_projector=projector,
                calibration=_CAL_12X,
                provider_surface=ConversationCompactProviderSurface("稳定前缀", None, "摘要系统"),
            ),
        )
    assert caught.value.code == "COMPACT_CANDIDATE_TOO_LARGE"
    # 删掉 keep (200 raw) 后剩余 145,871 raw -> calibrated = 175,046 >= 163,840。
    assert caught.value.capacity is not None
    assert caught.value.capacity.candidate_tokens == calibrated_compact_request_tokens(145_871, _CAL_12X)
    assert caught.value.capacity.fixed_tokens == calibrated_compact_request_tokens(140_000, _CAL_12X)
    assert caught.value.capacity.input_ceiling_tokens == _CEILING


def test_active_turn_204k_12x_reprojects_and_commits_with_consistent_diagnostics(carried_case, monkeypatch) -> None:  # noqa: F811
    case = carried_case
    case.agent.config = AgentConfig(
        auto_save_memory=True,
        model_context_window_tokens=_WINDOW,
        memory_compact_remote_enabled=False,
    )
    case.agent.backend = SimpleNamespace(name="fake", model_name="fake", max_tokens=0)
    case.thread = case.store.threads.update_atomic(
        case.thread.thread_id,
        lambda current: replace(
            current,
            loaded_tool_names=("heavy", "keep"),
            metadata={
                **current.metadata,
                "discovered_tool_history": ["heavy", "keep"],
                "pinned_tool_names": ["keep"],
            },
        ),
    )
    weights = {"heavy": 10_404, "keep": 200}
    monkeypatch.setattr(
        tool_discovery,
        "tool_schema_tokens",
        lambda _agent, names: {name: weights[name] for name in names if name in weights},
    )

    def project(summary, retained, generation, *, active_loaded_tool_names=None):
        if active_loaded_tool_names == ("keep",):
            return ConversationCompactProjection(135_669, object(), effective_loaded_tool_names_applied=True)
        return ConversationCompactProjection(146_071, object())

    result = _active_compact(
        case,
        request_projector=project,
        projected_tokens_before=180_000,
        calibration=_CAL_12X,
    )
    assert result.compacted and result.thread.loaded_tool_names == ("keep",)
    assert result.projected_tokens_after == 162_803
    assert result.request_projection is not None and result.request_projection.projected_tokens == 135_669


def test_active_turn_204k_12x_legacy_projector_deducts_raw_before_calibrating(carried_case, monkeypatch) -> None:  # noqa: F811
    case = carried_case
    case.agent.config = AgentConfig(
        auto_save_memory=True,
        model_context_window_tokens=_WINDOW,
        memory_compact_remote_enabled=False,
    )
    case.agent.backend = SimpleNamespace(name="fake", model_name="fake", max_tokens=0)
    case.thread = case.store.threads.update_atomic(
        case.thread.thread_id,
        lambda current: replace(
            current,
            loaded_tool_names=("heavy", "keep"),
            metadata={
                **current.metadata,
                "discovered_tool_history": ["heavy", "keep"],
                "pinned_tool_names": ["keep"],
            },
        ),
    )
    weights = {"heavy": 10_404, "keep": 200}
    monkeypatch.setattr(
        tool_discovery,
        "tool_schema_tokens",
        lambda _agent, names: {name: weights[name] for name in names if name in weights},
    )
    compat_result = _active_compact(
        case,
        request_projector=lambda *_a: ConversationCompactProjection(146_071, object()),
        projected_tokens_before=180_000,
        calibration=_CAL_12X,
    )
    assert compat_result.compacted and compat_result.thread.loaded_tool_names == ("keep",)


def test_real_recovery_and_send_preflight_agree_under_204k_12x_tool_trim(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        compact_request_budget,
        "generate_auxiliary_model_response",
        lambda _request: ModelResponse(text="已压缩旧历史并保留核心上下文。", backend="fake"),
    )
    store = ConversationStore(tmp_path / "store")
    thread = store.threads.get_or_create(
        {"canonical_user_id": "local/gw", "channel": "test", "channel_conversation_id": "gw", "channel_user_id": "local/gw"}
    )
    thread = store.threads.update_atomic(
        thread.thread_id,
        lambda current: replace(
            current,
            loaded_tool_names=("heavy", "keep"),
            metadata={
                **current.metadata,
                "discovered_tool_history": ["heavy", "keep"],
                "pinned_tool_names": ["keep"],
            },
        ),
    )
    # 构造两个真实可渲染工具：heavy 约 12k raw tokens，keep 极小，让截去 heavy 前校准值超 163,840、截后低于 163,840。
    heavy_spec = ToolModelSpec("heavy", "h" * 31_200, {"type": "object", "properties": {"x": {"type": "string"}}})
    keep_spec = ToolModelSpec("keep", "small tool", {"type": "object", "properties": {"y": {"type": "string"}}})
    specs_by_name = {"heavy": heavy_spec, "keep": keep_spec}

    def model_visible_specs(*, allowed_tools=None, loaded_tool_names=None, runtime_snapshot=None):
        names = loaded_tool_names if loaded_tool_names is not None else ("heavy", "keep")
        return [specs_by_name[name] for name in names if name in specs_by_name]

    snapshot = SimpleNamespace(
        available_tool_names=frozenset(specs_by_name),
        loaded_tool_names=(),
        runtime=lambda name: SimpleNamespace(model_spec=specs_by_name[name]) if name in specs_by_name else None,
    )
    tools_registry = SimpleNamespace(
        model_visible_specs=model_visible_specs,
        runtime_snapshot=lambda: snapshot,
    )
    config = AgentConfig(
        auto_save_memory=True,
        model_context_window_tokens=_WINDOW,
        memory_compact_remote_enabled=False,
        system_prompt="BASE_SYSTEM " + ("s " * 200_000),
    )
    backend = SimpleNamespace(name="fake", model_name="fake-model", max_tokens=0, reasoning_control="none")
    agent = SimpleNamespace(
        conversation_store=store,
        tools=tools_registry,
        home_paths=SimpleNamespace(owner_compact_dir=tmp_path / "compact"),
        backend=backend,
        prompts=PromptBuilder(config, tmp_path),
        config=config,
    )
    for index in range(4):
        store.messages.append(
            {
                "thread_id": thread.thread_id,
                "role": "user" if index % 2 == 0 else "assistant",
                "content": f"history turn {index} " + ("m " * 4000),
                "message_id": f"msg-{index}",
            }
        )
    thread = store.threads.load(thread.thread_id)
    pending, _errors = store.messages.after_compact_report(thread)
    pending = tuple(pending)
    policy = runtime_compact_policy(agent, thread=thread)
    assert (policy.trigger_tokens, policy.recovery_target_tokens) == (_CEILING, _TARGET)

    # 构造可复现的真实请求：带 31.2k 字符 heavy (~10.4k raw tokens) 时候选 raw ~ 146k (1.2x 校准 >= 163,840)，
    # 删去 heavy 后 raw ~ 135k (1.2x 校准 < 163,840)。
    prompt_text = "继续完成当前任务。" + ("u " * 110_000)
    applied_ctx = AppliedCompactContext(
        thread_id=thread.thread_id,
        scope=THREAD_COMPACT_SCOPE,
        view=resolve_compact_summary_view(agent, thread, THREAD_COMPACT_SCOPE),
    )
    initial_history = provider_history_messages_from_rows(pending)
    probe_params = ToolLoopExecuteParams(
        user_prompt=prompt_text,
        memories=[],
        runtime_injections=["# Conversation Context\n旧会话"],
        prompt_files=[],
        tool_catalog_section="",
        tool_recommendations_section="",
        tool_context=[],
        effective_on_chunk=None,
        allowed_tools=None,
        write_boundary=None,
        task_attributes={"conversation_thread_id": thread.thread_id},
        request_id="req-1",
        run_id="run-1",
        task_id="",
        one_shot_tool_calls=set(),
        executed_tools=[],
        archive_tool_calls=[],
        compact_context=applied_ctx,
        loaded_tool_names={"heavy", "keep"},
        live_archive_state={"loaded_tool_order": ("heavy", "keep")},
        tool_runtime_snapshot=snapshot,
        tool_protocol_snapshot=ToolProtocolSnapshot(
            "run-1",
            "native",
            ProviderToolCapability("fake", "local://fake", "fake-model", False, True, "test"),
        ),
        provider_history_messages=list(initial_history),
        conversation_history_seed=ConversationHistorySeed(
            messages=initial_history,
            compact_summary="",
            compact_generation=0,
        ),
    )

    @dataclass(frozen=True)
    class _HostState:
        compact_generation: int
        summary: str
        compact_context: object

    def project_candidate(_params, frozen, view):
        if not view.is_candidate:
            return SimpleNamespace(
                host_state=_HostState(thread.compact_generation, thread.summary, applied_ctx),
                params=_params,
                request_input=frozen,
                projection=project_tool_loop_request(frozen),
            )
        cand_ctx = project_recovery_compact_context(applied_ctx, view)
        seed = ConversationHistorySeed(
            messages=provider_history_messages_from_rows(view.messages),
            compact_summary=view.summary,
            compact_generation=view.compact_generation,
        )
        new_params = replace(
            _params,
            conversation_history_seed=seed,
            compact_context=cand_ctx,
            live_archive_state=dict(_params.live_archive_state),
        )
        new_params = replace(
            new_params,
            provider_history_messages=list(seed.messages),
        )
        prepared = replace(
            frozen,
            provider_history_messages=tuple(new_params.provider_history_messages),
        )
        return SimpleNamespace(
            host_state=_HostState(view.compact_generation, view.summary, cand_ctx),
            params=new_params,
            request_input=prepared,
            projection=project_tool_loop_request(prepared),
        )

    def wrapped_project(p, f, v):
        raw_mat = project_candidate(p, f, v)
        return CompactRecoveryMaterial(raw_mat.host_state, raw_mat.params, raw_mat.request_input, raw_mat.projection)

    source = ConversationCompactSource(
        thread=thread,
        messages=pending,
        policy=policy,
        recent_operation_evidence={},
        compact_context=applied_ctx,
    )
    recovery_obj = PreparedCompactRecovery(
        agent=agent,
        source=source,
        host_state=thread,
        matches_request=lambda p: p.request_id == "req-1",
        project_candidate=wrapped_project,
        force=True,
        trigger_source="preflight",
    )
    rendered_prompt = recovery_obj.render(
        agent,
        probe_params,
        PromptBuildRequest(
            user_prompt=prompt_text,
            memories=[],
            inject=["# Conversation Context\n旧会话"],
            prompt_files=[],
            system_prompt_override=None,
            context_scope="default",
            workspace_context_override="",
            tools=ToolSections(native_tool_use=True),
            clock_context_override="",
            stable_sections=None,
        ),
    )
    assert rendered_prompt is not None

    initial_snap = model_visible_context_snapshot(
        agent,
        replace(probe_params, live_archive_state=dict(probe_params.live_archive_state)),
        rendered_prompt,
    )
    surface_fp = initial_snap.context_surface_fingerprint
    # 写入 1.2x 耐久观测：raw=120,000 -> provider=144,000（select 边界在 select_steps 内冻结该观测）。
    store.threads.update_provider_context_observation(
        thread.thread_id,
        {
            "schema": "provider_context_observation.v3",
            "raw_estimated_tokens": 120_000,
            "provider_input_tokens": 144_000,
            "context_surface_fingerprint": surface_fp,
            "compact_generation": 0,
            "observed_at": 1.0,
        },
        expected_compact_generation=0,
    )
    thread = store.threads.load(thread.thread_id)
    recovery_obj.source = replace(source, thread=thread)
    recovery_obj.host_state = thread

    # 确认场景前提：不删 heavy 时，候选 raw 折算 1.2x 后 >= 163,840，且删去 heavy 后低于 163,840。
    cal = CompactRequestCalibration(120_000, 144_000, surface_fp, 0, CALIBRATION_SCOPE_DURABLE_THREAD)
    frozen_probe = capture_tool_loop_request(agent, probe_params, recovery_obj.prompt_input)
    cand_preview = project_candidate(
        probe_params,
        frozen_probe,
        SimpleNamespace(
            thread_id=thread.thread_id,
            is_candidate=True,
            messages=(),
            summary="已压缩旧历史并保留核心上下文。",
            compact_generation=1,
            operation_evidence={},
            provider_compaction={},
        ),
    )
    pre_trim_raw, _ = projected_model_context_components(cand_preview.projection)
    heavy_tokens = tool_schema_tokens(agent, ("heavy",))["heavy"]
    assert calibrated_compact_request_tokens(pre_trim_raw, cal) >= _CEILING
    assert calibrated_compact_request_tokens(pre_trim_raw - heavy_tokens, cal) < _CEILING

    committed_params, committed_prompt = recovery_obj.select(agent, probe_params, rendered_prompt)
    assert recovery_obj.committed is True
    assert recovery_obj.committed_thread.loaded_tool_names == ("keep",)
    assert committed_params.loaded_tool_names == {"keep"}
    assert [t["name"] for t in recovery_obj.resolved_input.native_tools] == ["keep"]

    # 重锚定观测必须使用采用后新工具表对应的 fingerprint 与 raw，否则 send preflight 会失配并回退未校准/误判。
    rebased_obs = committed_params.live_archive_state["_provider_context_observation"]
    post_snap = model_visible_context_snapshot(agent, committed_params, committed_prompt)
    assert rebased_obs["context_surface_fingerprint"] == post_snap.context_surface_fingerprint
    assert rebased_obs["context_surface_fingerprint"] != surface_fp
    assert post_snap.current_tokens < _CEILING
    assert preflight_context_pressure_response(
        SimpleNamespace(agent=agent, params=committed_params, prompt=committed_prompt)
    ) is None


def test_native_compact_204k_12x_remeasures_post_trim_and_rebases_adopted_fingerprint(tmp_path, monkeypatch) -> None:
    store = ConversationStore(tmp_path / "store")
    thread = store.threads.get_or_create(
        {"canonical_user_id": "local/nat", "channel": "test", "channel_conversation_id": "nat", "channel_user_id": "local/nat"}
    )
    thread = store.threads.update_atomic(
        thread.thread_id,
        lambda current: replace(
            current,
            loaded_tool_names=("heavy", "keep"),
            metadata={
                **current.metadata,
                "discovered_tool_history": ["heavy", "keep"],
                "pinned_tool_names": ["keep"],
            },
        ),
    )
    heavy_spec = ToolModelSpec("heavy", "h" * 31_200, {"type": "object", "properties": {"x": {"type": "string"}}})
    keep_spec = ToolModelSpec("keep", "small tool", {"type": "object", "properties": {"y": {"type": "string"}}})
    specs_by_name = {"heavy": heavy_spec, "keep": keep_spec}
    snapshot = SimpleNamespace(
        available_tool_names=frozenset(specs_by_name),
        loaded_tool_names=(),
        runtime=lambda name: SimpleNamespace(model_spec=specs_by_name[name]) if name in specs_by_name else None,
    )
    tools_registry = SimpleNamespace(
        model_visible_specs=lambda *, allowed_tools=None, loaded_tool_names=None, runtime_snapshot=None: [
            specs_by_name[n] for n in (loaded_tool_names if loaded_tool_names is not None else ("heavy", "keep"))
            if n in specs_by_name
        ],
        runtime_snapshot=lambda: snapshot,
    )
    config = AgentConfig(
        auto_save_memory=True,
        model_context_window_tokens=_WINDOW,
        memory_compact_remote_enabled=False,
        system_prompt="BASE_SYSTEM " + ("s" * 402_000),
    )
    agent = SimpleNamespace(
        conversation_store=store,
        tools=tools_registry,
        home_paths=SimpleNamespace(owner_compact_dir=tmp_path / "compact"),
        backend=SimpleNamespace(name="fake", model_name="fake-model", max_tokens=0, reasoning_control="none"),
        prompts=PromptBuilder(config, tmp_path),
        config=config,
    )
    prompt = "继续执行。"
    params = ToolLoopExecuteParams(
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
        request_id="req-nat",
        run_id="run-nat",
        task_id="",
        one_shot_tool_calls=set(),
        executed_tools=[],
        archive_tool_calls=[],
        loaded_tool_names={"heavy", "keep"},
        live_archive_state={"loaded_tool_order": ("heavy", "keep")},
        tool_runtime_snapshot=snapshot,
        tool_protocol_snapshot=ToolProtocolSnapshot(
            "run-nat",
            "native",
            ProviderToolCapability("fake", "local://fake", "fake-model", False, True, "test"),
        ),
        conversation_history_seed=ConversationHistorySeed(messages=(), compact_summary="", compact_generation=0),
    )
    pre_snap = model_visible_context_snapshot(agent, params, prompt)
    # 调低或校准使得 pre-trim >= 163,840，而删去 heavy 后 < 163,840。
    # 用 durable 观测反推使 pre-trim raw 恰好落入 [137,000, 147,000] 对应校准 [164,400, 176,400] 的比例（1.2x）。
    heavy_tokens = tool_schema_tokens(agent, ("heavy",))["heavy"]
    pre_raw = pre_snap.raw_estimated_tokens
    post_raw_expected = pre_raw - heavy_tokens
    assert pre_raw > post_raw_expected
    # 选择一个观测基准 raw_obs=pre_raw, provider_obs=ceil(pre_raw * 1.2) 并确保触发线在两者校准值之间。
    # 若直接用 204.8k 窗口，调高/构造合适的 provider_obs 比例或系统提示长度，使 pre_cal >= _CEILING 且 post_cal < _CEILING。
    ratio_obs_raw = 120_000
    # 目标：pre_raw * (provider_obs / 120_000) >= _CEILING 且 post_raw_expected * (provider_obs / 120_000) < _CEILING
    # 取 provider_obs = ceil(_CEILING * 120_000 / pre_raw) + 500 -> 肯定让 pre_cal >= _CEILING
    provider_obs = ((_CEILING * ratio_obs_raw) // pre_raw) + 500
    cal = CompactRequestCalibration(
        raw_estimated_tokens=ratio_obs_raw,
        provider_input_tokens=provider_obs,
        context_surface_fingerprint=pre_snap.context_surface_fingerprint,
        compact_generation=0,
        calibration_scope=CALIBRATION_SCOPE_DURABLE_THREAD,
    )
    pre_cal = calibrated_compact_request_tokens(pre_raw, cal)
    post_cal = calibrated_compact_request_tokens(post_raw_expected, cal)
    assert pre_cal >= _CEILING and post_cal < _CEILING

    from agent_py_agent.agent.conversation.live_tool_compact import LiveToolCompactBinding

    policy = runtime_compact_policy(agent, thread=thread)
    monkeypatch.setattr(
        service,
        "reduce_native_compact_candidate",
        lambda *_a, **_k: SimpleNamespace(dropped_pairs=1, after_tokens=pre_cal),
    )
    monkeypatch.setattr(service, "_emit_native_compact_progress", lambda *_a, **_k: None)
    monkeypatch.setattr(service, "_emit_native_compact_failed", lambda *_a, **_k: None)
    monkeypatch.setattr(service, "_native_compact_progress_values", lambda *_a, **_k: {})
    monkeypatch.setattr(service, "_native_tool_result_count", lambda *_a: 0)
    monkeypatch.setattr(service, "_publish_native_ir_compaction", lambda *_a, **_k: None)

    def fake_commit(_agent, _params, _plan, *, after_tokens, post_trim_tokens=None, raw_after_tokens=None):
        selector = service._native_tool_selector(
            _agent, _params, _plan, after_tokens, raw_after_tokens=raw_after_tokens,
        )
        committed_tools = selector(thread)
        return service._NativeCompactCommit(
            1,
            replace(thread, compact_generation=1, loaded_tool_names=committed_tools),
            (),
        )

    monkeypatch.setattr(service, "_commit_native_ir_generation", fake_commit)
    plan = SimpleNamespace(
        semantic_summary="摘要内容",
        progress_generation=1,
        provider_compaction=None,
        target_tokens=policy.recent_tail_tokens,
        trigger_tokens=policy.trigger_tokens,
        recovery_target_tokens=policy.recovery_target_tokens,
        covered_tool_identities=None,
        binding=LiveToolCompactBinding(store=store, thread=thread),
        policy=policy,
        calibration=cal,
        prompt=prompt,
        before_tokens=pre_cal + 5_000,
        forced=False,
    )

    def estimator() -> int:
        raw = model_visible_context_snapshot(agent, params, prompt).raw_estimated_tokens
        return calibrated_compact_request_tokens(raw, cal)

    dropped = service._apply_native_compact_plan(agent, params, estimator, plan)
    assert dropped == 1
    assert params.loaded_tool_names == {"keep"}
    assert [t["name"] for t in resolve_native_tools(agent, params)] == ["keep"]

    rebased_obs = params.live_archive_state["_provider_context_observation"]
    adopted_snap = model_visible_context_snapshot(agent, params, prompt)
    assert rebased_obs["context_surface_fingerprint"] == adopted_snap.context_surface_fingerprint
    assert rebased_obs["context_surface_fingerprint"] != pre_snap.context_surface_fingerprint
    assert adopted_snap.current_tokens < _CEILING
    assert preflight_context_pressure_response(SimpleNamespace(agent=agent, params=params, prompt=prompt)) is None


def test_commit_active_turn_compact_tolerates_stub_request_without_calibration(tmp_path) -> None:
    from agent_py_agent.agent.conversation import active_turn_compact
    from agent_py_agent.agent.conversation.compact_scope import CompactScope
    from agent_py_agent.agent.conversation.live_tool_compact import LiveToolCompactBinding

    store = ConversationStore(tmp_path / "store")
    thread = store.threads.get_or_create(
        {"canonical_user_id": "local/stub", "channel": "test", "channel_conversation_id": "stub", "channel_user_id": "local/stub"}
    )
    binding = LiveToolCompactBinding(store, thread, CompactScope(kind="turn", turn_id="turn-1"))
    agent = SimpleNamespace(
        conversation_store=store,
        home_paths=SimpleNamespace(owner_compact_dir=tmp_path / "compact"),
        tools=SimpleNamespace(runtime_snapshot=lambda: None),
        config=AgentConfig(auto_save_memory=True),
    )
    plan = SimpleNamespace(
        binding=binding,
        source_call_ids=("call-1",),
        source_tool_refs=({"run_id": "run", "attempt_id": "att", "turn_id": "turn-1", "call_id": "call-1"},),
        retained_tool_refs=(),
        retained_call_ids=(),
        projected_tokens_before=10,
        visible_records=(),
        policy=SimpleNamespace(
            context_window_tokens=100,
            trigger_percent=90,
            trigger_tokens=90,
            recovery_target_tokens=50,
        ),
        progress={},
    )
    request = SimpleNamespace(
        request_id="req",
        attempt_id="att",
        compact_context=None,
        interrupt_check=None,
        progress_callback=None,
    )

    updated = active_turn_compact._commit_active_turn_compact(agent, plan, request, "summary", 5)

    assert updated.compact_generation == 1


_CAL_400K_100K = CompactRequestCalibration(
    raw_estimated_tokens=400_000,
    provider_input_tokens=100_000,
    context_surface_fingerprint="u" * 64,
    compact_generation=0,
    calibration_scope=CALIBRATION_SCOPE_CURRENT_RUN,
)


def test_current_run_below_shrink_floor_raw_over_target_and_crossing_selector(monkeypatch) -> None:
    from agent_py_agent.agent.tooling.tool_search_state import fit_active_loaded_tool_names

    # current_run 观测 400,000 -> 100,000 在 400,000 下方按 ceil(raw/2) 折算，target=122,880 对应局部上界 245,760。
    assert raw_over_target_tokens(
        projected_tokens=167_869,
        target_tokens=_TARGET,
        calibration=_CAL_400K_100K,
        raw_projected_tokens=335_737,
    ) == 335_737 - 245_760

    # 跨边界穿越复现：423,000 (cal=123,000) -> 删 24,032 后 398,968 (cal=199,484，落入不可行缺口)
    # -> 继续删 75,032 + 80,000 后 243,936 (cal=121,968 <= 122,880) 才停止，保留高优先级 extra 与 keep。
    weights = {
        "cross_a": 24_032,
        "mid_b": 75_032,
        "mid_c": 80_000,
        "extra": 5_000,
        "keep": 500,
    }
    monkeypatch.setattr(
        tool_discovery,
        "tool_schema_tokens",
        lambda _agent, names: {name: weights[name] for name in names if name in weights},
    )
    agent = SimpleNamespace(tools=SimpleNamespace(runtime_snapshot=lambda: None))
    thread = _thread_with_tools(("cross_a", "mid_b", "mid_c", "extra", "keep"), pins=("keep",))
    selector = compact_tool_selector(
        thread,
        (),
        agent=agent,
        projected_tokens=123_000,
        target_tokens=_TARGET,
        calibration=_CAL_400K_100K,
        raw_projected_tokens=423_000,
    )
    assert selector(thread) == ("extra", "keep")

    direct = fit_active_loaded_tool_names(
        ("cross_a", "mid_b", "mid_c", "extra", "keep"),
        discovered_names=("cross_a", "mid_b", "mid_c", "extra", "keep"),
        protected_tool_names={"keep"},
        tool_schema_tokens=weights,
        over_target_tokens=0,
        raw_tokens=423_000,
        fits_raw_tokens=lambda raw: calibrated_compact_request_tokens(raw, _CAL_400K_100K) <= _TARGET,
    )
    assert direct == ("extra", "keep")


def test_real_recovery_and_send_preflight_under_204k_current_run_below_shrink_floor(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        compact_request_budget,
        "generate_auxiliary_model_response",
        lambda _request: ModelResponse(text="保留关键上下文并压缩历史。", backend="fake"),
    )

    def _run_case(*, pins: tuple[str, ...]):
        store = ConversationStore(tmp_path / ("pinned" if "heavy" in pins else "trimmed") / "store")
        thread = store.threads.get_or_create(
            {"canonical_user_id": "local/gw-cur", "channel": "test", "channel_conversation_id": "gw-cur", "channel_user_id": "local/gw-cur"}
        )
        thread = store.threads.update_atomic(
            thread.thread_id,
            lambda current: replace(
                current,
                loaded_tool_names=("heavy", "keep"),
                metadata={
                    **current.metadata,
                    "discovered_tool_history": ["heavy", "keep"],
                    "pinned_tool_names": list(pins),
                },
            ),
        )
        heavy_spec = ToolModelSpec("heavy", "h" * 31_200, {"type": "object", "properties": {"x": {"type": "string"}}})
        keep_spec = ToolModelSpec("keep", "small tool", {"type": "object", "properties": {"y": {"type": "string"}}})
        specs_by_name = {"heavy": heavy_spec, "keep": keep_spec}

        def model_visible_specs(*, allowed_tools=None, loaded_tool_names=None, runtime_snapshot=None):
            names = loaded_tool_names if loaded_tool_names is not None else ("heavy", "keep")
            return [specs_by_name[name] for name in names if name in specs_by_name]

        snapshot = SimpleNamespace(
            available_tool_names=frozenset(specs_by_name),
            loaded_tool_names=(),
            runtime=lambda name: SimpleNamespace(model_spec=specs_by_name[name]) if name in specs_by_name else None,
        )
        tools_registry = SimpleNamespace(
            model_visible_specs=model_visible_specs,
            runtime_snapshot=lambda: snapshot,
        )
        config = AgentConfig(
            auto_save_memory=True,
            model_context_window_tokens=_WINDOW,
            memory_compact_remote_enabled=False,
            system_prompt="BASE_SYSTEM " + ("s " * 485_000),
        )
        backend = SimpleNamespace(name="fake", model_name="fake-model", max_tokens=0, reasoning_control="none")
        agent = SimpleNamespace(
            conversation_store=store,
            tools=tools_registry,
            home_paths=SimpleNamespace(owner_compact_dir=tmp_path / "compact"),
            backend=backend,
            prompts=PromptBuilder(config, tmp_path),
            config=config,
        )
        for index in range(4):
            store.messages.append(
                {
                    "thread_id": thread.thread_id,
                    "role": "user" if index % 2 == 0 else "assistant",
                    "content": f"history turn {index} " + ("m " * 60_000),
                    "message_id": f"cur-msg-{index}",
                }
            )
        thread = store.threads.load(thread.thread_id)
        pending, _errors = store.messages.after_compact_report(thread)
        pending = tuple(pending)
        policy = runtime_compact_policy(agent, thread=thread)
        assert (policy.trigger_tokens, policy.recovery_target_tokens) == (_CEILING, _TARGET)

        prompt_text = "继续完成当前阶段任务。" + ("u " * 3_000)
        applied_ctx = AppliedCompactContext(
            thread_id=thread.thread_id,
            scope=THREAD_COMPACT_SCOPE,
            view=resolve_compact_summary_view(agent, thread, THREAD_COMPACT_SCOPE),
        )
        initial_history = provider_history_messages_from_rows(pending)
        probe_params = ToolLoopExecuteParams(
            user_prompt=prompt_text,
            memories=[],
            runtime_injections=["# Conversation Context\n旧会话"],
            prompt_files=[],
            tool_catalog_section="",
            tool_recommendations_section="",
            tool_context=[],
            effective_on_chunk=None,
            allowed_tools=None,
            write_boundary=None,
            task_attributes={"conversation_thread_id": thread.thread_id},
            request_id="req-cur-1",
            run_id="run-cur-1",
            task_id="",
            one_shot_tool_calls=set(),
            executed_tools=[],
            archive_tool_calls=[],
            compact_context=applied_ctx,
            loaded_tool_names={"heavy", "keep"},
            live_archive_state={"loaded_tool_order": ("heavy", "keep")},
            tool_runtime_snapshot=snapshot,
            tool_protocol_snapshot=ToolProtocolSnapshot(
                "run-cur-1",
                "native",
                ProviderToolCapability("fake", "local://fake", "fake-model", False, True, "test"),
            ),
            provider_history_messages=list(initial_history),
            conversation_history_seed=ConversationHistorySeed(
                messages=initial_history,
                compact_summary="",
                compact_generation=0,
            ),
        )

        @dataclass(frozen=True)
        class _HostState:
            compact_generation: int
            summary: str
            compact_context: object

        def project_candidate(_params, frozen, view):
            if not view.is_candidate:
                return SimpleNamespace(
                    host_state=_HostState(thread.compact_generation, thread.summary, applied_ctx),
                    params=_params,
                    request_input=frozen,
                    projection=project_tool_loop_request(frozen),
                )
            cand_ctx = project_recovery_compact_context(applied_ctx, view)
            seed = ConversationHistorySeed(
                messages=provider_history_messages_from_rows(view.messages),
                compact_summary=view.summary,
                compact_generation=view.compact_generation,
            )
            new_params, prepared = replace_recovery_history(
                _params,
                frozen,
                history_seed=seed,
                injection_index=0,
                injection=f"# Conversation Context\n{view.summary}",
                compact_context=cand_ctx,
            )
            return SimpleNamespace(
                host_state=_HostState(view.compact_generation, view.summary, cand_ctx),
                params=new_params,
                request_input=prepared,
                projection=project_tool_loop_request(prepared),
            )

        def wrapped_project(p, f, v):
            raw_mat = project_candidate(p, f, v)
            return CompactRecoveryMaterial(raw_mat.host_state, raw_mat.params, raw_mat.request_input, raw_mat.projection)

        source = ConversationCompactSource(
            thread=thread,
            messages=pending,
            policy=policy,
            recent_operation_evidence={},
            compact_context=applied_ctx,
        )
        recovery_obj = PreparedCompactRecovery(
            agent=agent,
            source=source,
            host_state=thread,
            matches_request=lambda p: p.request_id == "req-cur-1",
            project_candidate=wrapped_project,
            force=True,
            trigger_source="preflight",
        )
        rendered_prompt = recovery_obj.render(
            agent,
            probe_params,
            PromptBuildRequest(
                user_prompt=prompt_text,
                memories=[],
                inject=["# Conversation Context\n旧会话"],
                prompt_files=[],
                system_prompt_override=None,
                context_scope="default",
                workspace_context_override="",
                tools=ToolSections(native_tool_use=True),
                clock_context_override="",
                stable_sections=None,
            ),
        )
        assert rendered_prompt is not None
        initial_snap = model_visible_context_snapshot(
            agent,
            replace(probe_params, live_archive_state=dict(probe_params.live_archive_state)),
            rendered_prompt,
        )
        surface_fp = initial_snap.context_surface_fingerprint
        store.threads.update_provider_context_observation(
            thread.thread_id,
            {
                "schema": "provider_context_observation.v3",
                "raw_estimated_tokens": 400_000,
                "provider_input_tokens": 100_000,
                "context_surface_fingerprint": surface_fp,
                "compact_generation": 0,
                "observed_at": 1.0,
            },
            expected_compact_generation=0,
        )
        thread = store.threads.load(thread.thread_id)
        recovery_obj.source = replace(source, thread=thread)
        recovery_obj.host_state = thread
        return agent, store, thread, pending, probe_params, rendered_prompt, recovery_obj, project_candidate, surface_fp

    agent, store, thread, pending, probe_params, rendered_prompt, recovery_obj, project_candidate, surface_fp = _run_case(
        pins=("keep",),
    )
    cal = CompactRequestCalibration(400_000, 100_000, surface_fp, 0, CALIBRATION_SCOPE_CURRENT_RUN)
    frozen_probe = capture_tool_loop_request(agent, probe_params, recovery_obj.prompt_input)
    source_raw, _ = projected_model_context_components(project_tool_loop_request(frozen_probe))
    cand_preview = project_candidate(
        probe_params,
        frozen_probe,
        SimpleNamespace(
            thread_id=thread.thread_id,
            is_candidate=True,
            messages=(),
            summary="保留关键上下文并压缩历史。",
            compact_generation=1,
            operation_evidence={},
            provider_compaction={},
        ),
    )
    pre_trim_raw, _ = projected_model_context_components(cand_preview.projection)
    heavy_tokens = tool_schema_tokens(agent, ("heavy",))["heavy"]
    assert source_raw >= 400_000 and calibrated_compact_request_tokens(source_raw, cal) >= _CEILING
    assert pre_trim_raw < 400_000 and calibrated_compact_request_tokens(pre_trim_raw, cal) >= _CEILING
    assert calibrated_compact_request_tokens(pre_trim_raw - heavy_tokens, cal) < _CEILING

    committed_params, committed_prompt = recovery_obj.select(agent, probe_params, rendered_prompt)
    assert recovery_obj.committed is True
    assert recovery_obj.committed_thread.compact_generation == 1
    assert recovery_obj.committed_thread.loaded_tool_names == ("keep",)
    assert committed_params.loaded_tool_names == {"keep"}
    assert [t["name"] for t in recovery_obj.resolved_input.native_tools] == ["keep"]
    outgoing_projection = project_tool_loop_request(recovery_obj.resolved_input)
    assert outgoing_projection.status == "ready"
    assert [t["name"] for t in outgoing_projection.tools] == ["keep"]
    assert "保留关键上下文并压缩历史。" in str(outgoing_projection.messages)
    assert "继续完成当前阶段任务。" in str(outgoing_projection.prompt)
    assert "继续完成当前阶段任务。" in str(outgoing_projection.provider_prompt)

    rebased_obs = committed_params.live_archive_state["_provider_context_observation"]
    post_snap = model_visible_context_snapshot(agent, committed_params, committed_prompt)
    assert rebased_obs["context_surface_fingerprint"] == post_snap.context_surface_fingerprint
    assert rebased_obs["context_surface_fingerprint"] != surface_fp
    assert post_snap.current_tokens < _CEILING
    assert preflight_context_pressure_response(
        SimpleNamespace(agent=agent, params=committed_params, prompt=committed_prompt)
    ) is None

    # 若 heavy 也被钉住形成受保护超大底线，恢复仍必须拒绝且原历史、代次与加载表保持不变。
    agent_p, store_p, thread_p, pending_p, probe_p, rendered_p, recovery_p, _, _ = _run_case(
        pins=("heavy", "keep"),
    )
    with pytest.raises(ConversationCompactError) as caught:
        recovery_p.select(agent_p, probe_p, rendered_p)
    assert caught.value.code == "COMPACT_CANDIDATE_TOO_LARGE" or isinstance(
        caught.value.__cause__, ConversationCompactError
    )
    cause = caught.value.__cause__ if isinstance(caught.value.__cause__, ConversationCompactError) else caught.value
    assert cause.code == "COMPACT_CANDIDATE_TOO_LARGE"
    persisted = store_p.threads.load(thread_p.thread_id)
    assert persisted.compact_generation == 0
    assert persisted.loaded_tool_names == ("heavy", "keep")
    after_msgs, _ = store_p.messages.after_compact_report(persisted)
    assert [m.message_id for m in after_msgs] == [m.message_id for m in pending_p]


def test_transcript_active_turn_and_native_selectors_converge_below_shrink_floor(
    tmp_path, carried_case, monkeypatch  # noqa: F811
) -> None:
    weights = {"heavy": 10_440, "keep": 200}
    monkeypatch.setattr(
        tool_discovery,
        "tool_schema_tokens",
        lambda _agent, names: {name: weights[name] for name in names if name in weights},
    )

    # 1) Transcript 链路：335,737 raw (cal=167,869 >= 163,840) -> 删去 heavy 后 325,298 raw (cal=162,649 < 163,840)。
    agent, store, thread = _transcript_env(tmp_path / "tx", monkeypatch)

    def tx_projector(view):
        if not view.is_candidate:
            return ConversationCompactProjection(495_332, object())
        if view.active_loaded_tool_names == ("keep",):
            return ConversationCompactProjection(325_298, object(), effective_loaded_tool_names_applied=True)
        return ConversationCompactProjection(335_737, object())

    tx_result = prepare_conversation_context(
        agent,
        store,
        thread,
        options=ConversationCompactOptions(
            force=True,
            request_projector=tx_projector,
            calibration=_CAL_400K_100K,
            provider_surface=ConversationCompactProviderSurface("稳定前缀", None, "摘要系统"),
        ),
    )
    assert tx_result.compacted and tx_result.thread.compact_generation == 1
    assert tx_result.thread.loaded_tool_names == ("keep",)
    assert tx_result.projected_tokens == 162_649

    # Transcript 受保护超大底线：heavy 不可删时拒绝并保持 generation=0、loaded_tool_names 不变。
    agent_p, store_p, thread_p = _transcript_env(tmp_path / "tx-pin", monkeypatch, pins=("heavy", "keep"))
    with pytest.raises(ConversationCompactError) as tx_err:
        prepare_conversation_context(
            agent_p,
            store_p,
            thread_p,
            options=ConversationCompactOptions(
                force=True,
                request_projector=lambda view: ConversationCompactProjection(
                    335_737 if view.is_candidate else 495_332, object()
                ),
                calibration=_CAL_400K_100K,
                provider_surface=ConversationCompactProviderSurface("稳定前缀", None, "摘要系统"),
            ),
        )
    assert tx_err.value.code == "COMPACT_CANDIDATE_TOO_LARGE"
    assert store_p.threads.load(thread_p.thread_id).compact_generation == 0
    assert store_p.threads.load(thread_p.thread_id).loaded_tool_names == ("heavy", "keep")

    # 2) Active-turn 链路：preview 与 commit 消费同一冻结预选测量，在 400k/100k 下方收敛。
    case = carried_case
    case.agent.config = AgentConfig(
        auto_save_memory=True,
        model_context_window_tokens=_WINDOW,
        memory_compact_remote_enabled=False,
    )
    case.agent.backend = SimpleNamespace(name="fake", model_name="fake", max_tokens=0)
    case.thread = case.store.threads.update_atomic(
        case.thread.thread_id,
        lambda current: replace(
            current,
            loaded_tool_names=("heavy", "keep"),
            metadata={
                **current.metadata,
                "discovered_tool_history": ["heavy", "keep"],
                "pinned_tool_names": ["keep"],
            },
        ),
    )

    def active_project(summary, retained, generation, *, active_loaded_tool_names=None):
        if active_loaded_tool_names == ("keep",):
            return ConversationCompactProjection(325_298, object(), effective_loaded_tool_names_applied=True)
        return ConversationCompactProjection(335_737, object())

    active_result = _active_compact(
        case,
        request_projector=active_project,
        projected_tokens_before=495_332,
        calibration=_CAL_400K_100K,
    )
    assert active_result.compacted and active_result.thread.loaded_tool_names == ("keep",)
    assert active_result.projected_tokens_after == 162_649

    # 3) Native 链路：_native_tool_selector / _native_post_trim_tokens / _apply_native_compact_plan 一致收缩并重锚定。
    n_store = ConversationStore(tmp_path / "native" / "store")
    n_thread = n_store.threads.get_or_create(
        {"canonical_user_id": "local/nat-cur", "channel": "test", "channel_conversation_id": "nat-cur", "channel_user_id": "local/nat-cur"}
    )
    n_thread = n_store.threads.update_atomic(
        n_thread.thread_id,
        lambda current: replace(
            current,
            loaded_tool_names=("heavy", "keep"),
            metadata={
                **current.metadata,
                "discovered_tool_history": ["heavy", "keep"],
                "pinned_tool_names": ["keep"],
            },
        ),
    )
    heavy_spec = ToolModelSpec("heavy", "h" * 31_200, {"type": "object", "properties": {"x": {"type": "string"}}})
    keep_spec = ToolModelSpec("keep", "small tool", {"type": "object", "properties": {"y": {"type": "string"}}})
    specs_by_name = {"heavy": heavy_spec, "keep": keep_spec}
    n_snapshot = SimpleNamespace(
        available_tool_names=frozenset(specs_by_name),
        loaded_tool_names=(),
        runtime=lambda name: SimpleNamespace(model_spec=specs_by_name[name]) if name in specs_by_name else None,
    )
    n_registry = SimpleNamespace(
        model_visible_specs=lambda *, allowed_tools=None, loaded_tool_names=None, runtime_snapshot=None: [
            specs_by_name[n] for n in (loaded_tool_names if loaded_tool_names is not None else ("heavy", "keep"))
            if n in specs_by_name
        ],
        runtime_snapshot=lambda: n_snapshot,
    )
    n_config = AgentConfig(
        auto_save_memory=True,
        model_context_window_tokens=_WINDOW,
        memory_compact_remote_enabled=False,
        system_prompt="BASE_SYSTEM " + ("s " * 955_000),
    )
    n_agent = SimpleNamespace(
        conversation_store=n_store,
        tools=n_registry,
        home_paths=SimpleNamespace(owner_compact_dir=tmp_path / "native" / "compact"),
        backend=SimpleNamespace(name="fake", model_name="fake-model", max_tokens=0, reasoning_control="none"),
        prompts=PromptBuilder(n_config, tmp_path / "native"),
        config=n_config,
    )
    n_prompt = "继续执行。" + ("s " * 485_000)
    n_params = ToolLoopExecuteParams(
        user_prompt=n_prompt,
        memories=[],
        runtime_injections=[],
        prompt_files=[],
        tool_catalog_section="",
        tool_recommendations_section="",
        tool_context=[],
        effective_on_chunk=None,
        allowed_tools=None,
        write_boundary=None,
        task_attributes={"conversation_thread_id": n_thread.thread_id},
        request_id="req-nat-cur",
        run_id="run-nat-cur",
        task_id="",
        one_shot_tool_calls=set(),
        executed_tools=[],
        archive_tool_calls=[],
        loaded_tool_names={"heavy", "keep"},
        live_archive_state={"loaded_tool_order": ("heavy", "keep")},
        tool_runtime_snapshot=n_snapshot,
        tool_protocol_snapshot=ToolProtocolSnapshot(
            "run-nat-cur",
            "native",
            ProviderToolCapability("fake", "local://fake", "fake-model", False, True, "test"),
        ),
        conversation_history_seed=ConversationHistorySeed(messages=(), compact_summary="", compact_generation=0),
    )
    n_snap = model_visible_context_snapshot(n_agent, n_params, n_prompt)
    n_cal = CompactRequestCalibration(
        raw_estimated_tokens=400_000,
        provider_input_tokens=100_000,
        context_surface_fingerprint=n_snap.context_surface_fingerprint,
        compact_generation=0,
        calibration_scope=CALIBRATION_SCOPE_CURRENT_RUN,
    )
    n_pre_raw = n_snap.raw_estimated_tokens
    n_pre_cal = calibrated_compact_request_tokens(n_pre_raw, n_cal)
    n_post_cal = calibrated_compact_request_tokens(n_pre_raw - weights["heavy"], n_cal)
    assert n_pre_raw < 400_000 and n_pre_cal >= _CEILING and n_post_cal < _CEILING

    from agent_py_agent.agent.conversation.live_tool_compact import LiveToolCompactBinding

    n_policy = runtime_compact_policy(n_agent, thread=n_thread)
    monkeypatch.setattr(
        service,
        "reduce_native_compact_candidate",
        lambda *_a, **_k: SimpleNamespace(dropped_pairs=1, after_tokens=n_pre_cal),
    )
    monkeypatch.setattr(service, "_emit_native_compact_progress", lambda *_a, **_k: None)
    monkeypatch.setattr(service, "_emit_native_compact_failed", lambda *_a, **_k: None)
    monkeypatch.setattr(service, "_native_compact_progress_values", lambda *_a, **_k: {})
    monkeypatch.setattr(service, "_native_tool_result_count", lambda *_a: 0)
    monkeypatch.setattr(service, "_publish_native_ir_compaction", lambda *_a, **_k: None)

    def fake_native_commit(_agent, _params, _plan, *, after_tokens, post_trim_tokens=None, raw_after_tokens=None):
        sel = service._native_tool_selector(
            _agent, _params, _plan, after_tokens, raw_after_tokens=raw_after_tokens,
        )
        return service._NativeCompactCommit(
            1,
            replace(n_thread, compact_generation=1, loaded_tool_names=sel(n_thread)),
            (),
        )

    monkeypatch.setattr(service, "_commit_native_ir_generation", fake_native_commit)
    n_plan = SimpleNamespace(
        semantic_summary="摘要内容",
        progress_generation=1,
        provider_compaction=None,
        target_tokens=n_policy.recent_tail_tokens,
        trigger_tokens=n_policy.trigger_tokens,
        recovery_target_tokens=n_policy.recovery_target_tokens,
        covered_tool_identities=None,
        binding=LiveToolCompactBinding(store=n_store, thread=n_thread),
        policy=n_policy,
        calibration=n_cal,
        prompt=n_prompt,
        before_tokens=n_pre_cal + 5_000,
        forced=False,
    )

    def n_estimator() -> int:
        raw = model_visible_context_snapshot(n_agent, n_params, n_prompt).raw_estimated_tokens
        return calibrated_compact_request_tokens(raw, n_cal)

    assert service._apply_native_compact_plan(n_agent, n_params, n_estimator, n_plan) == 1
    assert n_params.loaded_tool_names == {"keep"}
    assert [t["name"] for t in resolve_native_tools(n_agent, n_params)] == ["keep"]
    adopted_snap = model_visible_context_snapshot(n_agent, n_params, n_prompt)
    assert adopted_snap.current_tokens < _CEILING
    assert preflight_context_pressure_response(
        SimpleNamespace(agent=n_agent, params=n_params, prompt=n_prompt)
    ) is None
