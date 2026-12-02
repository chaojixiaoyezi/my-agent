# LLM: Compact 提交边界的已发现工具保留按 schema 体积收缩；投影装得下时结果与按数量选择逐项相同（Prompt Cache 不变），
#   超出恢复目标时只删低优先级、未钉住、保留窗口未用的工具，保留项相对顺序不变，名字仍留在发现史可重搜。
# 模块用途: 验证纯选择、selector 锁外预算、live/active-turn 与 transcript 两条提交路径的工具表收缩与不变量。
from __future__ import annotations

import json
from types import SimpleNamespace

from agent_py_agent.agent.backends.base import ModelResponse
from agent_py_agent.agent.conversation import compact_request_budget
from agent_py_agent.agent.conversation.authority import CONVERSATION_TRANSCRIPT_AUTHORITATIVE_ATTR
from agent_py_agent.agent.conversation.compact import (
    ConversationCompactOptions,
    prepare_conversation_context,
)
from agent_py_agent.agent.conversation.compact_projection import ConversationCompactProjection
from agent_py_agent.agent.conversation.compact_provider_surface import (
    ConversationCompactProviderSurface,
)
from agent_py_agent.agent.conversation.live_tool_compact import (
    LiveToolCompactBinding,
    LiveToolCompactCommitRequest,
    commit_live_tool_compact,
)
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.conversation.tool_discovery import (
    CompactToolBudget,
    active_tools_for_compact,
    compact_tool_selector,
    tool_schema_tokens,
)
from agent_py_agent.agent.tooling.models import ToolModelSpec
from agent_py_agent.agent.tooling.tool_search_state import (
    fit_active_loaded_tool_names,
    resolve_active_loaded_tool_names,
)

# 每个名字的 schema 体积（描述字符数）；heavy_* 模拟 business_activity 这类两万 token 级的一次性工具。
_SIZES = {"pinned_big": 30_000, "heavy_old": 60_000, "heavy_mid": 45_000, "used_big": 30_000,
          "light_a": 300, "light_b": 300, "fresh_big": 30_000}
_HISTORY = ("pinned_big", "heavy_old", "heavy_mid", "used_big", "light_a", "light_b")


# 函数用途: 构造只读注册表替身，runtime_snapshot().runtime(name).model_spec 返回真实 ToolModelSpec。
def _registry():
    specs = {name: ToolModelSpec(name, "d" * size, {"type": "object", "properties": {}}) for name, size in _SIZES.items()}
    snapshot = SimpleNamespace(runtime=lambda name: SimpleNamespace(model_spec=specs[name]) if name in specs else None)
    return SimpleNamespace(runtime_snapshot=lambda: snapshot)


# 函数用途: 内存线程替身，只带 Compact 选择会读取的字段。
def _thread(loaded=_HISTORY, history=_HISTORY, pins=("pinned_big",), revisions=None):
    return SimpleNamespace(loaded_tool_names=tuple(loaded), metadata={
        "discovered_tool_history": list(history), "pinned_tool_names": list(pins),
        "discovered_tool_revisions": dict(revisions or {}),
    })


# 函数用途: 未超出恢复目标时纯收缩函数原样返回，超出时按优先级从低到高只删不受保护且有权重的项。
def test_fit_is_identity_within_target_and_drops_lowest_priority_unprotected_first():
    selected = resolve_active_loaded_tool_names(_HISTORY, pinned_tool_names=("pinned_big",))
    assert selected == _HISTORY
    weights = {"pinned_big": 10_000, "heavy_old": 20_000, "heavy_mid": 15_000, "used_big": 10_000,
               "light_a": 100, "light_b": 100}
    for over in (0, -1):
        assert fit_active_loaded_tool_names(selected, discovered_names=_HISTORY, tool_schema_tokens=weights,
                                            over_target_tokens=over) == selected
    pruned = fit_active_loaded_tool_names(
        selected, discovered_names=_HISTORY, recent_used_tool_names=("used_big",),
        protected_tool_names={"pinned_big", "used_big"}, tool_schema_tokens=weights, over_target_tokens=20_001,
    )
    # 最低优先级=最早发现且未用：pinned_big 受保护跳过，heavy_old 不够，再删 heavy_mid；轻量与保护项及相对顺序不变。
    assert pruned == ("pinned_big", "used_big", "light_a", "light_b")
    nothing_left = fit_active_loaded_tool_names(
        selected, discovered_names=_HISTORY, protected_tool_names=set(_HISTORY), tool_schema_tokens=weights,
        over_target_tokens=10**9,
    )
    assert nothing_left == selected


# 函数用途: Prompt Cache 不变量：预算为空或提交后投影装得下时，选择与今天的按数量结果同名同序。
def test_selection_identical_to_count_only_when_projection_fits():
    thread = _thread()
    baseline = active_tools_for_compact(thread)
    weights = tool_schema_tokens(SimpleNamespace(tools=_registry()), _HISTORY)
    for over in (0, -50_000):
        budget = CompactToolBudget(over, weights, tuple(thread.loaded_tool_names))
        assert active_tools_for_compact(thread, budget=budget) == baseline
    agent = SimpleNamespace(tools=_registry())
    fits = compact_tool_selector(thread, (), agent=agent, projected_tokens=90_000, target_tokens=100_000)
    assert fits.keywords["budget"] is None  # 装得下且不并入新名：不建预算、不估算 schema。
    assert fits(thread) == baseline == compact_tool_selector(thread, ())(thread)


# 函数用途: 超出时按真实估算删低优先级重工具；钉住、保留窗口在用和基线后新发现的工具都保留，顺序不变。
def test_selection_prunes_heavy_unused_tools_but_keeps_pins_used_and_fresh():
    thread = _thread(loaded=(*_HISTORY, "fresh_big"), history=(*_HISTORY, "fresh_big"),
                     revisions={"fresh_big": 2})
    agent = SimpleNamespace(tools=_registry())
    weights = tool_schema_tokens(agent, (*_HISTORY, "fresh_big"))
    assert weights["heavy_old"] > weights["heavy_mid"] > weights["light_a"] > 0
    selector = compact_tool_selector(thread, (), agent=agent, projected_tokens=100_000 + weights["heavy_old"],
                                     target_tokens=100_000, retained_used_tool_names=("used_big",))
    budget = selector.keywords["budget"]
    assert budget.over_target_tokens == weights["heavy_old"]
    # 锁内读到并发重搜后的最新线程：fresh_big 版本高于基线，视同钉住。
    latest = _thread(loaded=(*_HISTORY, "fresh_big"), history=(*_HISTORY, "fresh_big"),
                     revisions={"fresh_big": 3})
    result = selector(latest)
    assert result == ("pinned_big", "heavy_mid", "used_big", "light_a", "light_b", "fresh_big")
    deep = compact_tool_selector(thread, (), agent=agent, projected_tokens=10**7, target_tokens=100_000,
                                 retained_used_tool_names=("used_big",))(latest)
    assert deep == ("pinned_big", "used_big", "fresh_big")


# 函数用途: 先前按容量删掉的名字仍在发现史；下一次提交按数量重新并入它们会再超目标时同样不并入，避免逐代来回抖动。
def test_previously_pruned_tools_are_not_readded_when_they_would_overflow():
    thread = _thread(loaded=("pinned_big", "used_big", "light_a", "light_b"))
    readded = ("pinned_big", "used_big", "light_a", "light_b", "heavy_old", "heavy_mid")
    assert active_tools_for_compact(thread) == readded  # 今天的按数量选择会把重工具按发现史追加回表尾。
    agent = SimpleNamespace(tools=_registry())
    selector = compact_tool_selector(thread, (), agent=agent, projected_tokens=95_000, target_tokens=100_000)
    assert selector.keywords["budget"] is not None
    assert selector(thread) == ("pinned_big", "used_big", "light_a", "light_b")
    roomy = compact_tool_selector(thread, (), agent=agent, projected_tokens=10_000, target_tokens=100_000)
    assert roomy(thread) == readded  # 容量足够时照旧并入，行为与今天相同。


_POLICY = SimpleNamespace(context_window_tokens=200_000, trigger_percent=72, trigger_tokens=147_456,
                          recovery_target_tokens=110_592)


# 函数用途: 写入带工具发现史的真实线程，返回带替身注册表的 agent 与绑定。
def _live_environment(tmp_path, loaded=_HISTORY):
    from dataclasses import replace

    store = ConversationStore(tmp_path / "store")
    thread = store.threads.get_or_create({"canonical_user_id": "local/test", "channel": "test",
                                         "channel_conversation_id": "size", "channel_user_id": "local/test"})
    thread = store.threads.update_atomic(thread.thread_id, lambda current: replace(
        current, loaded_tool_names=tuple(loaded),
        metadata={**current.metadata, "discovered_tool_history": list(_HISTORY), "pinned_tool_names": ["pinned_big"]}))
    agent = SimpleNamespace(conversation_store=store, tools=_registry(),
                            home_paths=SimpleNamespace(owner_compact_dir=tmp_path / "compact"))
    return agent, store, LiveToolCompactBinding(store=store, thread=thread)


# 函数用途: 构造一次活动回合工具压缩提交请求（四元来源/保留边界与真实提交链一致）。
def _live_request(after_tokens, turn_tool_names=()):
    source = {"run_id": "run", "attempt_id": "attempt", "turn_id": "run:attempt:turn", "call_id": "call-1"}
    return LiveToolCompactCommitRequest(
        summary="complete replacement", source_tool_call_ids=("call-1",), retained_tool_call_ids=(),
        projected_tokens_before=147_500, projected_tokens_after=after_tokens, policy=_POLICY,
        request_id="request", attempt_id="attempt", source_tool_refs=(source,), turn_tool_names=turn_tool_names,
    )


# 函数用途: live/active-turn 提交：超出目标时线程工具表按体积收缩到目标内，本回合用过的工具保留；装得下时与今天相同。
def test_live_commit_prunes_thread_tools_to_target_and_keeps_turn_tools(tmp_path):
    agent, store, binding = _live_environment(tmp_path)
    weights = tool_schema_tokens(agent, _HISTORY)
    after = _POLICY.recovery_target_tokens + weights["heavy_old"] + weights["heavy_mid"] // 2
    updated = commit_live_tool_compact(agent, binding, _live_request(after, turn_tool_names=("heavy_mid",)))
    assert updated.compact_generation == 1
    # heavy_old 最低优先级且未用先删；pinned_big 钉住；heavy_mid 本回合用过保留，于是再删 used_big 补足。
    assert updated.loaded_tool_names == ("pinned_big", "heavy_mid", "light_a", "light_b")
    dropped = set(_HISTORY) - set(updated.loaded_tool_names)
    assert after - sum(weights[name] for name in dropped) <= _POLICY.recovery_target_tokens
    assert updated.metadata["discovered_tool_history"] == list(_HISTORY)  # 发现史不删，可再次 tool_search。

    agent2, _store2, binding2 = _live_environment(tmp_path / "fits")
    unchanged = commit_live_tool_compact(agent2, binding2, _live_request(_POLICY.recovery_target_tokens))
    assert unchanged.loaded_tool_names == _HISTORY == binding2.thread.loaded_tool_names


# 函数用途: transcript 提交（真实 prepare_conversation_context + 宿主投影器）：超目标时剪掉保留尾部未用的重工具。
def test_transcript_commit_prunes_heavy_tools_and_small_session_keeps_selection(tmp_path, monkeypatch):
    monkeypatch.setattr(compact_request_budget, "generate_auxiliary_model_response",
                        lambda _request: ModelResponse(text="保留合成测试工作。", backend="fake"))

    # 函数用途: 生成写满历史的线程与按需计量的投影器，返回提交后的线程。
    def run(root, extra_tokens):
        from agent_py_agent.agent.agent_core.runtime.context_compactor import runtime_compact_policy

        agent, store, binding = _live_environment(root)
        agent.backend = SimpleNamespace(name="fake", model_name="fake", max_tokens=128)
        agent.prompts = SimpleNamespace(build=lambda prompt, *_a, **_k: prompt)
        agent.config = SimpleNamespace(model_context_window_tokens=204_800, memory_compact_remote_enabled=False)
        thread_id = binding.thread.thread_id
        for index in range(4):
            store.messages.append({"thread_id": thread_id, "role": "user" if index % 2 == 0 else "assistant",
                                   "content": f"turn {index} " + "w " * 200, "message_id": f"m-{index}"})
        thread = store.threads.load(thread_id)
        target = runtime_compact_policy(agent, thread=thread).recovery_target_tokens

        # 函数用途: 原请求视图报告压缩前大小，候选视图报告“恢复目标 + extra”的完整下一请求大小。
        def projector(view):
            return ConversationCompactProjection(target + extra_tokens if view.is_candidate else target * 2,
                                                 material=object())

        result = prepare_conversation_context(agent, store, thread, options=ConversationCompactOptions(
            force=True, request_projector=projector,
            provider_surface=ConversationCompactProviderSurface("稳定前缀", None, "摘要系统")))
        assert result.compacted and result.thread.compact_generation == 1
        return result, target, tool_schema_tokens(agent, _HISTORY)

    probe, _target, weights = run(tmp_path / "probe", -1)
    assert probe.thread.loaded_tool_names == _HISTORY  # 装得下：与今天的选择同名同序。
    extra = weights["heavy_old"] // 2
    over, target, weights = run(tmp_path / "over", extra)
    assert over.projected_tokens == target + extra
    kept = over.thread.loaded_tool_names
    dropped = [name for name in _HISTORY if name not in kept]
    assert dropped and "pinned_big" in kept
    assert kept == tuple(name for name in _HISTORY if name in kept)  # 保留项相对 wire 顺序不变
    assert over.projected_tokens - sum(weights[name] for name in dropped) <= target
    assert over.thread.metadata["discovered_tool_history"] == list(_HISTORY)
    assert json.dumps(sorted(dropped)) != "[]"


# 函数用途: 同回合采用：提交改了线程工具表时跟随提交表（提交顺序在前），本回合用过与独有的名字保留；提交未改表时材料原样。
def test_in_turn_adoption_only_removes_committed_pruning_and_keeps_turn_tools():
    from agent_py_agent.agent.agent_core._runtime_params import ToolLoopExecuteParams
    from agent_py_agent.agent.agent_core.compact_request_recovery import (
        CompactRecoveryMaterial,
        _adopt_committed_tool_pruning,
    )

    source = SimpleNamespace(thread=_thread(), policy=_POLICY)
    committed = _thread(loaded=("pinned_big", "light_a", "light_b"))
    snapshot, allowed = object(), ["x"]

    # LLM: 生产候选参数与恢复材料都是冻结 dataclass（真实 gateway 回合曾因就地赋值 FrozenInstanceError 失败），
    #   这里用真实类型钉住“不就地改、经 replace 交回新材料”。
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
        over = material(container)
        original = over.params.loaded_tool_names
        adopted = _adopt_committed_tool_pruning(
            over, source, SimpleNamespace(thread=committed, projected_tokens_after=120_000),
        )
        # 提交表顺序在前（与下一回合按线程表播种一致），其后是本回合归档在用的 heavy_mid 与本回合独有的 local_only。
        expected = ("pinned_big", "light_a", "light_b", "heavy_mid", "local_only")
        assert adopted.params.live_archive_state["loaded_tool_order"] == expected
        assert adopted.params.loaded_tool_names == container(expected)
        assert over.params.loaded_tool_names is original
        assert original == container([*_HISTORY, "local_only"])  # 共享的原容器不被就地改写
        assert adopted.params.allowed_tools is allowed and adopted.params.tool_runtime_snapshot is snapshot
        assert adopted.host_state is over.host_state


def test_calibrated_two_pass_reentry_and_crossing_convergence(monkeypatch):
    from agent_py_agent.agent.conversation import tool_discovery
    from agent_py_agent.agent.conversation.compact_calibration import (
        CALIBRATION_SCOPE_CURRENT_RUN,
        CALIBRATION_SCOPE_DURABLE_THREAD,
        CALIBRATION_SCOPE_OWNER_RATIO,
        CompactRequestCalibration,
        calibrated_compact_request_tokens,
    )

    cal_cur = CompactRequestCalibration(
        raw_estimated_tokens=400_000,
        provider_input_tokens=100_000,
        calibration_scope=CALIBRATION_SCOPE_CURRENT_RUN,
    )
    target = 122_880

    # 1) 两遍优先级与重入保护：低于 400k 观测基线的候选 (335,737 -> cal 167,869 > 122,880)
    #    第一遍先拒基线外重入 reentry_old，再按优先级从低到高删未钉住、未在用的基线 heavy_old、heavy_mid，
    #    直到装入目标或无更多可删项；pins、retained_used 与高版本重搜 fresh 全部保留且顺序不变。
    weights = {
        "reentry_old": 8_000,
        "pinned_big": 10_000,
        "heavy_old": 45_000,
        "heavy_mid": 45_000,
        "used_big": 10_000,
        "fresh_big": 10_000,
        "keep": 500,
    }
    monkeypatch.setattr(
        tool_discovery,
        "tool_schema_tokens",
        lambda _agent, names: {name: weights[name] for name in names if name in weights},
    )
    agent = SimpleNamespace(tools=SimpleNamespace(runtime_snapshot=lambda: None))
    baseline = ("pinned_big", "heavy_old", "heavy_mid", "used_big", "fresh_big", "keep")
    history = ("reentry_old", *baseline)
    thread = SimpleNamespace(
        loaded_tool_names=baseline,
        metadata={
            "discovered_tool_history": list(history),
            "pinned_tool_names": ["pinned_big"],
            "discovered_tool_revisions": {"fresh_big": 1},
        },
    )
    sel = compact_tool_selector(
        thread,
        (),
        agent=agent,
        projected_tokens=calibrated_compact_request_tokens(335_737, cal_cur),
        target_tokens=target,
        retained_used_tool_names=("used_big",),
        calibration=cal_cur,
        raw_projected_tokens=335_737,
    )
    latest = SimpleNamespace(
        loaded_tool_names=baseline,
        metadata={
            "discovered_tool_history": list(history),
            "pinned_tool_names": ["pinned_big"],
            "discovered_tool_revisions": {"fresh_big": 2},
        },
    )
    # 335,737 - 45,000 - 45,000 = 245,737 -> ceil(245,737/2)=122,869 <= 122,880；reentry_old 不入表，keep 留存。
    assert sel(latest) == ("pinned_big", "used_big", "fresh_big", "keep")

    # 2) 跨越 400k 观测基线进入不可行缺口后再恢复：423,000 -> 398,968 (cal=199,484) -> 243,936 (cal=121,968)。
    cross_weights = {"cross_a": 24_032, "cross_b": 70_000, "cross_c": 85_032, "extra": 2_000, "keep": 500}
    monkeypatch.setattr(
        tool_discovery,
        "tool_schema_tokens",
        lambda _agent, names: {name: cross_weights[name] for name in names if name in cross_weights},
    )
    cross_names = ("cross_a", "cross_b", "cross_c", "extra", "keep")
    cross_thread = _thread(loaded=cross_names, history=cross_names, pins=("keep",))
    cross_sel = compact_tool_selector(
        cross_thread,
        (),
        agent=agent,
        projected_tokens=123_000,
        target_tokens=target,
        calibration=cal_cur,
        raw_projected_tokens=423_000,
    )
    assert cross_sel(cross_thread) == ("extra", "keep")

    # 3) owner_ratio 与 durable_thread 口径同时继续按冻结前向语义收敛。
    for scope, raw_proj in (
        (CALIBRATION_SCOPE_OWNER_RATIO, 255_000),
        (CALIBRATION_SCOPE_DURABLE_THREAD, 255_000),
    ):
        cal_scope = CompactRequestCalibration(
            raw_estimated_tokens=400_000,
            provider_input_tokens=100_000,
            calibration_scope=scope,
        )
        proj_cal = calibrated_compact_request_tokens(raw_proj, cal_scope)
        scope_sel = compact_tool_selector(
            cross_thread,
            (),
            agent=agent,
            projected_tokens=proj_cal,
            target_tokens=target,
            calibration=cal_scope,
            raw_projected_tokens=raw_proj,
        )
        # 255,000 - 24,032 = 230,968 -> ceil(230,968/2) = 115,484 <= 122,880，只删 cross_a 即可装入。
        assert scope_sel(cross_thread) == ("cross_b", "cross_c", "extra", "keep")
