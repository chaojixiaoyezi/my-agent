# LLM: Batch 1 Compact 工具表修复回归：重入不挤掉已装得下的基线（ADV-1）、保留窗口在用名在数量截断前受保护（Q01）、
#   轮内 native Compact 获胜后运行中回合采用提交后的工具表（Q02/ADV-2）。不发真实模型请求，线程与注册表为内存/本地替身。
# 模块用途: 钉住 Compact 提交边界工具表的选择顺序、保护集合与运行中回合采用规则，以及“无变化不动参数”的缓存不变量。
from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.tool_discovery import (
    CompactToolBudget,
    active_tools_for_compact,
    compact_tool_selector,
)
from agent_py_agent.agent.tooling.tool_search_state import (
    fit_active_loaded_tool_names,
    resolve_active_loaded_tool_names,
)
from agent_py_agent.tests.test_active_turn_compact_projection import _compact as _active_compact
from agent_py_agent.tests.test_active_turn_compact_projection import (
    carried_case,  # noqa: F401 (pytest fixture)
)

_BASE = ("t1", "t2", "t3", "t4")


# 函数用途: 内存线程替身，只带 Compact 选择会读取的字段。
def _thread(loaded, history, pins=(), revisions=None):
    return SimpleNamespace(loaded_tool_names=tuple(loaded), metadata={
        "discovered_tool_history": list(history), "pinned_tool_names": list(pins),
        "discovered_tool_revisions": dict(revisions or {}),
    })


# 函数用途: 按 Fable 探针表构造一次提交的选择（目标 110,000；基线 t1..t4 各 2,000；heavy_a 在基线之后发现）。
def _fable(heavy, *, retained=(), heavy_oldest=False, projected=100_000, target=110_000, history=None):
    names = history if history is not None else (("heavy_a", *_BASE) if heavy_oldest else (*_BASE, "heavy_a"))
    weights = {**dict.fromkeys(_BASE, 2_000), "heavy_a": heavy}
    budget = CompactToolBudget(projected - target, weights, _BASE, frozenset(retained))
    return active_tools_for_compact(_thread(_BASE, names), budget=budget)


# 函数用途: ADV-1 验收表 A–F：装得下的基线不为未受保护的重入名让位；保护项、最旧重入、装得下的重入与超目标剪裁照旧。
@pytest.mark.parametrize(("case", "kwargs", "expected"), [
    ("A", {"heavy": 20_000}, _BASE),
    ("B", {"heavy": 15_000}, _BASE),
    ("C", {"heavy": 20_000, "retained": _BASE}, _BASE),
    ("D", {"heavy": 20_000, "heavy_oldest": True}, _BASE),
    ("E", {"heavy": 8_000}, (*_BASE, "heavy_a")),
    ("F", {"heavy": 0, "retained": ("t4",), "projected": 119_693, "target": 110_592, "history": _BASE}, ("t4",)),
])
def test_adv1_fable_matrix_keeps_fitting_baseline(case, kwargs, expected):
    assert _fable(**kwargs) == expected, case


# 函数用途: 受保护的重入名（新近重搜或保留窗口在用）仍按原设计挤掉不受保护的基线；基线超目标时先拒不受保护的重入。
def test_adv1_protected_readdition_still_trims_baseline_and_over_target_declines_readdition_first():
    weights = {**dict.fromkeys(_BASE, 2_000), "heavy_a": 7_000}
    fresh = _thread(_BASE, (*_BASE, "heavy_a"), revisions={"heavy_a": 2})
    budget = CompactToolBudget(-1_000, weights, _BASE)
    # heavy_a 版本高于锁外基线 1 → 视同钉住；超出 6,000 由最低优先级的不受保护基线 t1..t3 补足。
    assert active_tools_for_compact(fresh, baseline_discovery_revisions={"heavy_a": 1}, budget=budget) == (
        "t4", "heavy_a")
    used = CompactToolBudget(-1_000, weights, _BASE, frozenset({"heavy_a"}))
    assert active_tools_for_compact(_thread(_BASE, (*_BASE, "heavy_a")), budget=used) == ("t4", "heavy_a")
    over = CompactToolBudget(3_000, weights, _BASE)
    # 基线本身超 3,000：先拒不受保护的重入 heavy_a，再按优先级从最旧删基线 t1、t2。
    assert active_tools_for_compact(_thread(_BASE, (*_BASE, "heavy_a")), budget=over) == ("t3", "t4")
    # 直接调用方不传基线时保持单次扫描的原行为（兼容）。
    assert fit_active_loaded_tool_names((*_BASE, "heavy_a"), discovered_names=(*_BASE, "heavy_a"),
                                        tool_schema_tokens=weights, over_target_tokens=3_000) == ("t3", "t4", "heavy_a")


_MANY = tuple(f"n{index:02d}" for index in range(33))


# 函数用途: Q01：超过默认 32 项时，保留窗口/本回合在用的旧名在数量截断前受保护；无保护项时仍按原优先级截断。
def test_q01_turn_used_name_survives_count_truncation_without_budget():
    thread = _thread(_MANY, _MANY)
    agent = SimpleNamespace(tools=SimpleNamespace(runtime_snapshot=lambda: None))
    plain = compact_tool_selector(thread, (), agent=agent, projected_tokens=50_000, target_tokens=100_000)
    assert plain(thread) == _MANY[1:] == resolve_active_loaded_tool_names(_MANY)  # 最旧且未用的 n00 被截断（不变）
    used = compact_tool_selector(thread, (), agent=agent, projected_tokens=50_000, target_tokens=100_000,
                                 retained_used_tool_names=("n00",))
    selected = used(thread)
    assert "n00" in selected and len(selected) == 32
    assert selected == tuple(name for name in _MANY if name != "n01")  # 让位的是下一个最低优先级，wire 顺序不变


# 函数用途: Q01 的 Astra 复现：32 个当前名、33 个历史名且超目标，归档在用的最旧名在数量与体积两道筛选后都保留。
def test_q01_archived_in_use_name_survives_both_stages_over_target():
    loaded, history = _MANY[:32], _MANY
    weights = dict.fromkeys(history, 1_000)
    budget = CompactToolBudget(5_000, weights, loaded, frozenset({"n00"}))
    selected = active_tools_for_compact(_thread(loaded, history), budget=budget)
    assert "n00" in selected
    assert selected == tuple(name for name in history if name in selected)
    # 先拒不受保护的重入 n32，再删最旧的不受保护基线；总计回到目标内。
    assert "n32" not in selected and len(selected) == 32 - 5


# 函数用途: 用真实注册表与冻结 ToolLoopExecuteParams 搭一个运行中的 native 回合（workflows=large、package_build=keep 已加载）。
def _native_turn(tmp_path, monkeypatch, *, archive=()):
    from agent_py_agent.agent.agent_core._runtime_params import ToolLoopExecuteParams
    from agent_py_agent.agent.tooling.runtime_contracts import (
        ProviderToolCapability,
        ToolProtocolSnapshot,
    )
    from agent_py_agent.tests.test_compactcall_websocket import _setup

    agent, thread, _, _ = _setup(tmp_path, monkeypatch, False)
    agent.tools.catalog_default_deferral_enabled = True
    params = ToolLoopExecuteParams(
        user_prompt="", memories=[], runtime_injections=[], prompt_files=[], tool_catalog_section="",
        tool_recommendations_section="", tool_context=[], effective_on_chunk=None, allowed_tools=None,
        write_boundary=None, task_attributes={"conversation_thread_id": thread.thread_id}, request_id="r",
        run_id="run", task_id="", one_shot_tool_calls=set(), executed_tools=[], archive_tool_calls=list(archive),
        loaded_tool_names={"workflows", "package_build"},
        live_archive_state={"loaded_tool_order": ("workflows", "package_build")},
        tool_runtime_snapshot=agent.tools.runtime_snapshot(), tool_protocol_snapshot=ToolProtocolSnapshot(
            "run", "native", ProviderToolCapability("test", "local://test", "test", False, True, "test")),
    )
    agent._b1_thread = thread
    return agent, params


# 函数用途: 只替换计量/事件/提交这些外部边界，驱动真实 _apply_native_compact_plan 控制流；返回发布时看到的计量。
def _run_native_plan(monkeypatch, agent, params, *, baseline, committed, commit_error=None, after_tokens=120_000,
                     binding=None):
    from agent_py_agent.agent.agent_core import _tool_loop_service as service
    from agent_py_agent.agent.agent_core.native_tool_protocol import resolve_native_tools
    from agent_py_agent.agent.conversation import live_tool_compact

    monkeypatch.setattr(service, "reduce_native_compact_candidate",
                        lambda *_a, **_k: SimpleNamespace(dropped_pairs=1, after_tokens=after_tokens))
    monkeypatch.setattr(service, "_emit_native_compact_progress", lambda *_a, **_k: None)
    monkeypatch.setattr(service, "_emit_native_compact_failed", lambda *_a, **_k: None)
    monkeypatch.setattr(service, "_native_compact_progress_values", lambda *_a, **_k: {})
    monkeypatch.setattr(service, "_native_tool_result_count", lambda *_a: 0)
    monkeypatch.setattr(live_tool_compact, "record_live_tool_compact_failure", lambda *_a: None)
    published = {}

    # 函数用途: 赢得或输掉 CAS 的提交替身；获胜时交回提交后的线程工具表。
    def commit(*_a, **_k):
        if commit_error is not None:
            raise commit_error
        return service._NativeCompactCommit(1, SimpleNamespace(**{**vars(baseline_thread), "loaded_tool_names": committed}), ())

    # 函数用途: 记录发布前最终计量所见的原生工具名（即下一请求实际渲染的工具表）。
    def publish(_agent, _params, _plan, *, dropped, after_tokens, **_k):
        published["after_tokens"] = after_tokens
        return dropped

    monkeypatch.setattr(service, "_commit_native_ir_generation", commit)
    monkeypatch.setattr(service, "_publish_native_compact_result", publish)
    baseline_thread = SimpleNamespace(loaded_tool_names=tuple(baseline), compact_generation=0)
    plan = SimpleNamespace(
        semantic_summary="", progress_generation=1, provider_compaction=None, target_tokens=100_000,
        trigger_tokens=147_456, recovery_target_tokens=110_592, covered_tool_identities=None,
        binding=binding or SimpleNamespace(thread=baseline_thread),
        policy=SimpleNamespace(recovery_target_tokens=110_592),
    )
    # 计量器：下一请求实际渲染的原生工具 schema 名单长度，确保“完成计量看到采用后的表”可被断言。
    estimator = lambda: len(resolve_native_tools(agent, params) or [])  # noqa: E731
    return service._apply_native_compact_plan(agent, params, estimator, plan), published, estimator


# 函数用途: 返回下一请求实际渲染的已发现（延迟类）工具名：去掉空加载表时也会渲染的基础工具，按 wire 顺序。
def _rendered_discovered(agent, params):
    from agent_py_agent.agent.agent_core.native_tool_protocol import resolve_native_tools

    empty = replace(params, loaded_tool_names=set(), live_archive_state={"loaded_tool_order": ()})
    base = {tool["name"] for tool in resolve_native_tools(agent, empty)}
    return tuple(tool["name"] for tool in resolve_native_tools(agent, params) if tool["name"] not in base)


# 函数用途: 选一个未加载时不渲染（延迟类）、且不是 workflows/package_build 的已授权工具名，作本回合独有项。
def _another_deferred(agent, params):
    from agent_py_agent.agent.agent_core.native_tool_protocol import resolve_native_tools

    empty = replace(params, loaded_tool_names=set(), live_archive_state={"loaded_tool_order": ()})
    base = {tool["name"] for tool in resolve_native_tools(agent, empty)}
    return next(name for name in sorted(params.tool_runtime_snapshot.available_tool_names)
                if name not in base and name not in {"workflows", "package_build"})


# 函数用途: Q02 复现：轮内 native 提交胜出表仅 keep，运行中回合的下一请求不能再渲染 large；计量与发布看到采用后的表。
def test_q02_winning_native_commit_adopts_committed_table_into_running_turn(tmp_path, monkeypatch):
    agent, params = _native_turn(tmp_path, monkeypatch)
    assert _rendered_discovered(agent, params) == ("workflows", "package_build")
    before = params.loaded_tool_names
    dropped, published, estimator = _run_native_plan(
        monkeypatch, agent, params, baseline=("workflows", "package_build"), committed=("package_build",))
    assert dropped == 1
    assert _rendered_discovered(agent, params) == ("package_build",)
    assert params.loaded_tool_names == {"package_build"} and before == {"workflows", "package_build"}
    assert params.live_archive_state["loaded_tool_order"] == ("package_build",)
    assert published["after_tokens"] == estimator()  # 完成计量在采用之后


# 函数用途: Q02：提交新增的名字（授权内）按提交顺序并入，本回合归档在用与本回合独有的名字保留；未授权名不进表。
def test_q02_adoption_follows_committed_order_keeps_turn_names_and_never_widens(tmp_path, monkeypatch):
    agent, params = _native_turn(tmp_path, monkeypatch, archive=[{"tool": "workflows"}])
    local = _another_deferred(agent, params)
    object.__setattr__(params, "loaded_tool_names", {"workflows", "package_build", local})
    params.live_archive_state["loaded_tool_order"] = ("workflows", local, "package_build")
    _run_native_plan(monkeypatch, agent, params, baseline=("workflows", "package_build"),
                     committed=("package_build", "unregistered_tool", local))
    # package_build 提交保留；local 本回合独有且提交表也有，按提交顺序；workflows 本回合在用不删；未注册名不授权。
    assert params.live_archive_state["loaded_tool_order"] == ("package_build", local, "workflows")
    assert params.loaded_tool_names == {"package_build", local, "workflows"}
    assert _rendered_discovered(agent, params) == ("package_build", local, "workflows")


# 函数用途: 缓存不变量与失败边界：提交表与基线相同时参数对象原样；CAS 失败时运行中参数一点不变。
def test_q02_unchanged_commit_and_lost_cas_leave_running_params_untouched(tmp_path, monkeypatch):
    agent, params = _native_turn(tmp_path, monkeypatch)
    loaded, order = params.loaded_tool_names, params.live_archive_state["loaded_tool_order"]
    _run_native_plan(monkeypatch, agent, params, baseline=("workflows", "package_build"),
                     committed=("workflows", "package_build"))
    assert params.loaded_tool_names is loaded and params.live_archive_state["loaded_tool_order"] is order
    with pytest.raises(RuntimeError, match="cas lost"):
        _run_native_plan(monkeypatch, agent, params, baseline=("workflows", "package_build"),
                         committed=("package_build",), commit_error=RuntimeError("cas lost"))
    assert params.loaded_tool_names is loaded and params.live_archive_state["loaded_tool_order"] is order
    assert _rendered_discovered(agent, params) == ("workflows", "package_build")


# 函数用途: 审计控制值（候选 149,000、接受线 147,456、目标 110,592、可删 39,400）下的 schema 权重替身。
def _control_weights(monkeypatch, large, keep):
    from agent_py_agent.agent.conversation import tool_discovery

    weights = {large: 39_400, keep: 1_000}
    monkeypatch.setattr(tool_discovery, "tool_schema_tokens",
                        lambda _agent, names: {name: weights[name] for name in names if name in weights})


# 函数用途: Q03 native：原始计量达到触发线、但删去提交时会删的 39,400 后为 109,600 的候选必须提交并被本回合采用。
def test_q03_native_candidate_fitting_after_tool_trim_is_committed_and_adopted(tmp_path, monkeypatch):
    from agent_py_agent.agent.conversation.live_tool_compact import LiveToolCompactBinding

    agent, params = _native_turn(tmp_path, monkeypatch)
    _control_weights(monkeypatch, "workflows", "package_build")
    store = agent.conversation_store
    thread = store.threads.update_atomic(agent._b1_thread.thread_id, lambda current: replace(
        current, loaded_tool_names=("workflows", "package_build"),
        metadata={**current.metadata, "discovered_tool_history": ["workflows", "package_build"]}))
    dropped, _published, _estimator = _run_native_plan(
        monkeypatch, agent, params, baseline=("workflows", "package_build"), committed=("package_build",),
        after_tokens=149_000, binding=LiveToolCompactBinding(store=store, thread=thread))
    assert dropped == 1  # 基线代码在触发线处撤销候选（0 次提交）
    assert _rendered_discovered(agent, params) == ("package_build",)


# 函数用途: 写一个带工具发现史的真实线程与按需计量的投影器，跑真实 transcript Compact。
def _transcript_compact(tmp_path, monkeypatch, *, pins=(), seen=None):
    from agent_py_agent.agent.agent_core.runtime.context_compactor import runtime_compact_policy
    from agent_py_agent.agent.backends.base import ModelResponse
    from agent_py_agent.agent.conversation import compact_request_budget
    from agent_py_agent.agent.conversation.compact import (
        ConversationCompactOptions,
        prepare_conversation_context,
    )
    from agent_py_agent.agent.conversation.compact_projection import ConversationCompactProjection
    from agent_py_agent.agent.conversation.compact_provider_surface import (
        ConversationCompactProviderSurface,
    )
    from agent_py_agent.agent.conversation.store import ConversationStore

    monkeypatch.setattr(compact_request_budget, "generate_auxiliary_model_response",
                        lambda _request: ModelResponse(text="保留合成测试工作。", backend="fake"))
    _control_weights(monkeypatch, "heavy", "keep")
    store = ConversationStore(tmp_path / "store")
    thread = store.threads.get_or_create({"canonical_user_id": "local/test", "channel": "test",
                                         "channel_conversation_id": "q03", "channel_user_id": "local/test"})
    thread = store.threads.update_atomic(thread.thread_id, lambda current: replace(
        current, loaded_tool_names=("heavy", "keep"), metadata={
            **current.metadata, "discovered_tool_history": ["heavy", "keep"], "pinned_tool_names": list(pins)}))
    agent = SimpleNamespace(conversation_store=store, tools=None, home_paths=SimpleNamespace(
        owner_compact_dir=tmp_path / "compact"), backend=SimpleNamespace(name="fake", model_name="fake", max_tokens=128),
        prompts=SimpleNamespace(build=lambda prompt, *_a, **_k: prompt),
        config=SimpleNamespace(model_context_window_tokens=204_800, memory_compact_trigger_percent=72,
                               memory_compact_recovery_target_percent=54,
                               memory_compact_remote_enabled=False))
    for index in range(4):
        store.messages.append({"thread_id": thread.thread_id, "role": "user" if index % 2 == 0 else "assistant",
                               "content": f"turn {index} " + "w " * 200, "message_id": f"m-{index}"})
    thread = store.threads.load(thread.thread_id)
    if seen is not None:
        seen.update(store=store, thread_id=thread.thread_id)
    policy = runtime_compact_policy(agent, thread=thread)
    assert (policy.trigger_tokens, policy.recovery_target_tokens) == (147_456, 110_592)

    # 函数用途: 原请求视图报告压缩前大小，候选视图按提交前工具表报告 149,000。
    def projector(view):
        return ConversationCompactProjection(149_000 if view.is_candidate else 221_184, material=object())

    return prepare_conversation_context(agent, store, thread, options=ConversationCompactOptions(
        force=True, request_projector=projector,
        provider_surface=ConversationCompactProviderSurface("稳定前缀", None, "摘要系统")))


# 函数用途: Q03 transcript：可删 schema 是唯一超限原因时提交合法候选；提交表与预演同为 keep，结果仍报原计量。
def test_q03_transcript_candidate_fitting_after_tool_trim_commits(tmp_path, monkeypatch):
    result = _transcript_compact(tmp_path, monkeypatch)
    assert result.compacted and result.thread.compact_generation == 1
    assert result.thread.loaded_tool_names == ("keep",)
    assert result.projected_tokens == 149_000  # 按提交前工具表的计量；请求前恢复据此采用同一份删减
    assert result.thread.metadata["discovered_tool_history"] == ["heavy", "keep"]


# 函数用途: Q03：必留内容（钉住的 heavy）仍超上限时照旧 COMPACT_CANDIDATE_TOO_LARGE，诊断计量与接受门是同一受保护候选。
def test_q03_protected_minimum_still_reports_capacity_with_same_candidate(tmp_path, monkeypatch):
    from agent_py_agent.agent.conversation.compact_guard import ConversationCompactError

    with pytest.raises(ConversationCompactError) as caught:
        _transcript_compact(tmp_path, monkeypatch, pins=("heavy",))
    assert caught.value.code == "COMPACT_CANDIDATE_TOO_LARGE"
    assert caught.value.capacity.candidate_tokens == 149_000 - 1_000
    assert caught.value.capacity.input_ceiling_tokens == 147_456


# 函数用途: Q03 活动回合归档：完整请求到触发线、扣除提交时会删的可删 schema 后装进恢复目标的候选，与 transcript 同一接受门。
def test_q03_active_turn_candidate_fitting_after_tool_trim_commits(carried_case, monkeypatch):  # noqa: F811
    from agent_py_agent.agent.agent_core.runtime.context_compactor import runtime_compact_policy
    from agent_py_agent.agent.conversation import tool_discovery
    from agent_py_agent.agent.conversation.compact_projection import ConversationCompactProjection

    case = carried_case
    case.thread = case.store.threads.update_atomic(case.thread.thread_id, lambda current: replace(
        current, loaded_tool_names=("heavy", "keep"),
        metadata={**current.metadata, "discovered_tool_history": ["heavy", "keep"]}))
    policy = runtime_compact_policy(case.agent, thread=case.thread)
    weights = {"heavy": policy.trigger_tokens - policy.recovery_target_tokens + 1, "keep": 10}
    monkeypatch.setattr(tool_discovery, "tool_schema_tokens",
                        lambda _agent, names: {name: weights[name] for name in names if name in weights})
    result = _active_compact(case, request_projector=lambda *_: ConversationCompactProjection(
        policy.trigger_tokens, object()))
    assert result.compacted and result.thread.loaded_tool_names == ("keep",)
    assert result.projected_tokens_after == policy.trigger_tokens  # 计量仍按提交前工具表，宿主据此采用删减


# 函数用途: Q02 请求前恢复（Astra 复现）：装得下的提交按 pins 并入 heavy、挤掉 old，运行中请求须跟随提交表 keep,heavy。
def test_q02_pre_turn_recovery_adopts_committed_table_within_target():
    from agent_py_agent.agent.agent_core._runtime_params import ToolLoopExecuteParams
    from agent_py_agent.agent.agent_core.compact_request_recovery import (
        CompactRecoveryMaterial,
        _adopt_committed_tool_pruning,
    )

    history = ("old", "keep", "heavy")
    source = SimpleNamespace(thread=_thread(("old", "keep"), history, pins=("heavy",)),
                             policy=SimpleNamespace(recovery_target_tokens=110_592))
    budget = CompactToolBudget(100_000 - 110_592, {"old": 6_000, "keep": 1_000, "heavy": 12_000}, ("old", "keep"))
    committed = active_tools_for_compact(source.thread, budget=budget)
    assert committed == ("keep", "heavy")  # 钉住的 heavy 受保护，挤掉最旧的 old（受保护项行为不变）
    snapshot = SimpleNamespace(specs=tuple(SimpleNamespace(name=name) for name in history))
    for container in (list, set):
        params = ToolLoopExecuteParams(
            user_prompt="", memories=[], runtime_injections=[], prompt_files=[], tool_catalog_section="",
            tool_recommendations_section="", tool_context=[], effective_on_chunk=None, allowed_tools=None,
            write_boundary=None, task_attributes=None, request_id="r", run_id="run", task_id="t",
            one_shot_tool_calls=set(), executed_tools=[], archive_tool_calls=[], tool_runtime_snapshot=snapshot,
            loaded_tool_names=container(["old", "keep"]), live_archive_state={"loaded_tool_order": ("old", "keep")},
        )
        material = CompactRecoveryMaterial(host_state=object(), params=params, request_input=None, projection=None)
        result = SimpleNamespace(thread=_thread(committed, history, pins=("heavy",)), projected_tokens=100_000)
        adopted = _adopt_committed_tool_pruning(material, source, result)
        assert adopted.params.live_archive_state["loaded_tool_order"] == ("keep", "heavy")
        assert adopted.params.loaded_tool_names == container(("keep", "heavy"))
        assert params.loaded_tool_names == container(["old", "keep"])  # 共享的原容器不被就地改写
        unchanged = SimpleNamespace(thread=source.thread, projected_tokens=100_000)
        assert _adopt_committed_tool_pruning(material, source, unchanged) is material


_SEARCHED_WORKFLOWS = {"tool": "tool_search", "tool_round": 1, "ok": True,
                       "tool_result_envelope": {"tool_search": {"loaded_tool_names": ["workflows"]}}}


# 函数用途: 本回合经 tool_search 加载、尚未调用的工具：采用时不删（搜索结果仍在上下文里，删了下一次调用即不可用），
#   提交时的选择也把它当本回合持有来保护，接受门预演因此不把它算作可删。
def test_q02_turn_local_discovery_not_yet_called_is_kept_and_protected(tmp_path, monkeypatch):
    from agent_py_agent.agent.agent_core import _tool_loop_service as service
    from agent_py_agent.agent.conversation.live_tool_compact import LiveToolCompactBinding

    agent, params = _native_turn(tmp_path, monkeypatch, archive=[_SEARCHED_WORKFLOWS])
    _run_native_plan(monkeypatch, agent, params, baseline=("workflows", "package_build"), committed=("package_build",))
    assert params.live_archive_state["loaded_tool_order"] == ("package_build", "workflows")
    assert _rendered_discovered(agent, params) == ("package_build", "workflows")

    _control_weights(monkeypatch, "workflows", "package_build")
    store = agent.conversation_store
    thread = store.threads.update_atomic(agent._b1_thread.thread_id, lambda current: replace(
        current, loaded_tool_names=("workflows", "package_build"),
        metadata={**current.metadata, "discovered_tool_history": ["workflows", "package_build"]}))
    plan = SimpleNamespace(binding=LiveToolCompactBinding(store=store, thread=thread),
                           policy=SimpleNamespace(recovery_target_tokens=110_592))
    # workflows 受保护，只能删 package_build 的 1,000：预演不把本回合刚搜到的工具算作可删。
    assert service._native_tool_trim_tokens(agent, params, plan, 149_000) == 1_000
    object.__setattr__(params, "archive_tool_calls", [])
    assert service._native_tool_trim_tokens(agent, params, plan, 149_000) == 39_400


# 函数用途: Q01 终止性：受保护名本身超过 32 项时全部保留并结束；体积阶段受保护项超预算时也照样结束、不删受保护项。
def test_q01_oversized_protected_set_is_kept_whole_and_both_stages_terminate():
    names = tuple(f"p{index:02d}" for index in range(40))
    thread = _thread(names, names)
    budget = CompactToolBudget(10**6, dict.fromkeys(names, 1_000), names, frozenset(names))
    assert active_tools_for_compact(thread, budget=budget) == names
    assert active_tools_for_compact(thread, retained_used_tool_names=frozenset(names)) == names


# 函数用途: Q03：被拒候选不改持久工具表（预演不写线程，删减只在提交 CAS 内生效）。
def test_q03_rejected_candidate_leaves_persisted_table_untouched(tmp_path, monkeypatch):
    from agent_py_agent.agent.conversation.compact_guard import ConversationCompactError

    seen = {}
    with pytest.raises(ConversationCompactError):
        _transcript_compact(tmp_path, monkeypatch, pins=("heavy",), seen=seen)
    stored = seen["store"].threads.load(seen["thread_id"])
    assert stored.loaded_tool_names == ("heavy", "keep") and stored.compact_generation == 0
