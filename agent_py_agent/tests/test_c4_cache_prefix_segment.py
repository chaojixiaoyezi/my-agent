"""C4：多轮原生会话的 system/tools 前缀缓存断层根修与 request_surface.v3 接线。

线上证据（deepseek-flash，anthropic_compatible，零 Compact 的长 TUI 线程）：
- 回合边界 system 变化（上一轮删掉定时监控 → Skill/方法索引里的监控徽标变了），命中从 44 万掉到 1 万；
- 回合边界软预载（在用方法触发创作工具预载）改动原生工具表，命中掉到 system+旧工具表那一段；
- 原生轮次的 cache_diagnostic 一律 request_surface v2 / components_not_provided，看不出哪个组件变了。

这里用真实 SimpleAgent + 真实 Gateway 前台回合 + 真实组包与工具循环，只把供应商传输换成前缀缓存模拟器；
本机管理员（TUI 同款 local/main）与飞书普通用户 owner 同口径各走一遍。
"""

from __future__ import annotations

import json
import shutil
from dataclasses import replace
from io import BytesIO
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.tool_ir_history import project_native_prompt_history
from agent_py_agent.agent.backends import gateway_helpers, http
from agent_py_agent.agent.prompting_parts import builder as prompt_builder
from agent_py_agent.agent.prompting_parts.builder import (
    CATALOG_UPDATES_MAX_CHARS,
    StablePromptSections,
    freeze_segment_stable_sections,
    reset_segment_stable_sections,
)
from agent_py_agent.agent.prompting_parts.cache_layout import (
    CacheStructuredPrompt,
    prompt_cache_layout,
)
from agent_py_agent.tests.cache_prefix_simulator import PrefixCacheSimulator
from agent_py_agent.tests.test_cache_prefix_regression import (
    CROSS_TURN_HIT_FLOOR,
    CacheScenarioWire,
)
from agent_py_agent.tests.test_session_task_real_chain import (
    RealChain,
    _agent_config,
    _ready_gateway_paths,
    _select_scripted_model,
    _text_of,
)

_OWNERS = {
    "local-main": {},
    "feishu-user": {"my_agent_owner_provider": "feishu", "my_agent_owner_kind": "user",
                    "my_agent_owner_id": "c4-feishu"},
}
_SKILL = "c4-fresh-skill"
_PROMPTS = ("SIM-TURN1 第一条：看一下工作区。", "SIM-TURN2 第二条：继续看。", "SIM-TURN3 第三条：再看一次。",
            "SIM-TURN4 第四条：最后确认。")


@pytest.fixture(autouse=True)
def _fresh_segment_freeze():
    reset_segment_stable_sections()
    yield
    reset_segment_stable_sections()


# 类用途: 供应商 HTTP 响应替身（只替换物理连接；请求面摘要、尝试观察与重试仍走真实 gateway_helpers）。
class _FakeResponse(BytesIO):
    status = 200
    headers: dict = {}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


# LLM: 只替换物理连接：真实 post_json → _gateway_request_attempt（算 request_surface、发尝试事件）→ 这里把同一份
#   出站 payload 交给脚本与缓存模拟器，再把脚本响应按 HTTP 正文交回真实读取与解析。
# 函数用途: 让场景请求经过真实网关尝试链路，缓存诊断与线上一致。
def _route_through_gateway(monkeypatch, scenario) -> None:
    def urlopen(_req, request, **_options):
        body = scenario(SimpleNamespace(payload=request.payload))
        return _FakeResponse(json.dumps(body, ensure_ascii=False).encode("utf-8"))

    monkeypatch.setattr(http, "post_json", gateway_helpers.post_json)
    monkeypatch.setattr(gateway_helpers, "_gateway_urlopen", urlopen)


# 函数用途: 真实环境（同 test_cache_prefix_regression._environment），owner 可选本机管理员或飞书普通用户。
def _environment(tmp_path, monkeypatch, owner: str):
    from agent_py_agent.agent.core import SimpleAgent

    config = _agent_config(tmp_path, model_reasoning_effort="max", **_OWNERS[owner])
    config = replace(config, api_base="https://api.deepseek.com/v1", model_name="deepseek-v4-flash")
    agent = SimpleAgent(config, tmp_path / "root")
    _select_scripted_model(agent, config)
    simulator = PrefixCacheSimulator()
    scenario = CacheScenarioWire(simulator)
    _route_through_gateway(monkeypatch, scenario)
    chain = RealChain(agent, _ready_gateway_paths(agent), scenario, {}, scheduler=None)
    chain.open_session("SIM")
    return chain, simulator, scenario


# 函数用途: 在 owner 的 Skill 目录写一本新 Skill（模拟会话中途新学到/别处新建的技能，库存变化）。
def _write_skill(agent, name: str = _SKILL) -> None:
    folder = agent.home_paths.owner_home_dir / "skills" / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "SKILL.md").write_text(f"---\nname: {name}\ndescription: C4 新增的核对方法\n---\n\n先核对再交付。\n",
                                     encoding="utf-8")


# 函数用途: 取一次请求的 system 消息正文与工具表序列化（供逐字节比较）。
def _surface(payload: dict) -> tuple[str, str]:
    system = next((_text_of(message.get("content")) for message in payload.get("messages") or []
                   if message.get("role") == "system"), "")
    return system, json.dumps(payload.get("tools") or [], ensure_ascii=False, sort_keys=True)


# 函数用途: 跑完四轮，第一轮后新建 Skill、第三轮后删掉它，返回每轮首调下标。
def _run_inventory_turns(chain, simulator) -> list[int]:
    starts = []
    for index, prompt in enumerate(_PROMPTS):
        starts.append(len(simulator.calls))
        chain.ask("SIM", prompt)
        if index == 0:
            _write_skill(chain.agent)
        elif index == 2:
            shutil.rmtree(chain.agent.home_paths.owner_home_dir / "skills" / _SKILL)
    return starts


# LLM: 只包一层记录真实比较结果的旁听，不改返回值、从不抛错；Gateway 回合可能用 owner 池里的 agent 实例，
#   所以不读 chain.agent 的调用账本，而是在唯一比较入口旁听（主生成调用才会算请求面）。
# 函数用途: 记下本用例每次主调用的缓存诊断。
def _capture_diagnostics(monkeypatch) -> list[dict]:
    from agent_py_agent.agent.backends import cache_diagnostics

    captured: list[dict] = []
    original = cache_diagnostics.compare_request_surfaces

    def spy(previous, current):
        result = original(previous, current)
        try:
            captured.append(json.loads(json.dumps(result)))
        except Exception:
            pass
        return result

    monkeypatch.setattr(cache_diagnostics, "compare_request_surfaces", spy)
    return captured


# 函数用途: 读线程持久化的累计缓存变化计数（线上 /status 与 model_metrics_updated 用的同一份事实）。
def _thread_change_counts(chain) -> dict:
    thread = chain.agent.conversation_store.threads.require(chain.threads["SIM"])
    return dict((thread.model_metrics or {}).get("cache_change_counts") or {})


# ---- 1. 库存变化跨回合：system 与 tools 逐字节不变，变化只进动态尾巴 ---------------------------------------


@pytest.mark.parametrize("owner", sorted(_OWNERS))
def test_inventory_changes_between_turns_keep_system_and_tools_bytes(tmp_path, monkeypatch, owner):
    chain, simulator, scenario = _environment(tmp_path, monkeypatch, owner)
    diagnostics = _capture_diagnostics(monkeypatch)
    starts = _run_inventory_turns(chain, simulator)
    assert len(simulator.calls) == len(scenario.payloads)
    surfaces = [_surface(scenario.payloads[index]) for index in starts]
    assert surfaces[0][0], "system 消息必须承载固定前缀"
    assert [system for system, _tools in surfaces] == [surfaces[0][0]] * len(starts), "库存变化不能改动 system 字节"
    assert [tools for _system, tools in surfaces] == [surfaces[0][1]] * len(starts), "原生工具表跨回合逐字节不变"
    assert _SKILL not in surfaces[0][0]
    for index in starts[1:]:
        record = simulator.calls[index]
        assert record.hit_tokens >= CROSS_TURN_HIT_FLOOR * record.prompt_tokens, (index, record)
    texts = [json.dumps(scenario.payloads[index]["messages"], ensure_ascii=False) for index in starts]
    assert "# Catalog Updates" not in texts[0]
    assert "# Catalog Updates" in texts[1] and f"+ - {_SKILL}" in texts[1] or _SKILL in texts[1].split(
        "# Catalog Updates", 1)[-1], "新 Skill 只以行变化出现在动态尾巴"
    assert "此前列出的变化已不再适用" in texts[3], "回到冻结状态时清掉过期说明"
    assert len(diagnostics) == len(simulator.calls), (len(diagnostics), len(simulator.calls))
    assert all("system_changed" not in row["changes"] and "tools_changed" not in row["changes"]
               for row in diagnostics), diagnostics
    counts = _thread_change_counts(chain)
    assert not counts.get("system_changed") and not counts.get("tools_changed"), counts


# ---- 2. request_surface.v3 在原生工具循环里端到端生效，并能点名变化组件 -------------------------------------------


@pytest.mark.parametrize("owner", sorted(_OWNERS))
def test_native_loop_emits_v3_components_and_names_the_changed_component(tmp_path, monkeypatch, owner):
    chain, simulator, _scenario = _environment(tmp_path, monkeypatch, owner)
    diagnostics = _capture_diagnostics(monkeypatch)
    starts = []
    for index, prompt in enumerate(_PROMPTS[:3]):
        starts.append(len(simulator.calls))
        chain.ask("SIM", prompt)
        if index == 1:
            # 有意改系统指令（配置修改）：下一回合整体采用新固定前缀，诊断点名 system_prompt。
            chain.agent.config.system_prompt = (chain.agent.config.system_prompt or "") + "\n\nC4 运行中追加的系统指令"
    assert len(diagnostics) == len(simulator.calls), (len(diagnostics), len(simulator.calls))
    assert all(row["request_surface_version"] == "v3" for row in diagnostics), diagnostics
    assert diagnostics[0]["components_unavailable_reason"] == "baseline_unavailable"
    later = diagnostics[1:]
    assert all(row["system_components_comparable"] is True for row in later), later
    changed = [row for row in later if row.get("system_component_changes")]
    assert [row["system_component_changes"] for row in changed] == [["system_prompt"]], later
    assert diagnostics[starts[2]]["system_component_changes"] == ["system_prompt"]
    assert "system_changed" in diagnostics[starts[2]]["changes"]
    assert all("system_changed" not in row["changes"] for position, row in enumerate(diagnostics)
               if position not in (0, starts[2])), diagnostics
    counts = _thread_change_counts(chain)
    assert counts.get("system_changed") == 1 and counts.get("system_component:system_prompt") == 1, counts
    assert counts.get("system_components_comparable_calls") == len(diagnostics) - 1, counts


# ---- 3. 单元：投影保留逐组件摘要；冻结规则 ----------------------------------------------------------------------


def test_native_prompt_history_projection_keeps_stable_components():
    components = (("system_prompt", "0123456789abcdef"), ("tool_catalog", "fedcba9876543210"))
    prompt = CacheStructuredPrompt("STABLE", volatile_sections=(("prompt.workspace", "# Workspace Context\ncwd: /w"),),
                                   canonical_user_turn="# User Task\nhi", stable_components=components)
    projected, _history = project_native_prompt_history(type("P", (), {"tool_ir_history": []})(), prompt)
    layout = prompt_cache_layout(projected)
    assert layout is not None and layout.stable_prefix == "STABLE"
    assert layout.stable_components == components


def _sections(skill_index="- a\n- b", catalog="# Tools\n- x", system="SYS", files="# Prompt File: p\nv1"):
    parts = (("dynamic.prompt_files", files), ("dynamic.persona", ""), ("dynamic.skill_index", skill_index))
    return StablePromptSections(system_prompt=system, owner_scope="OWNER",
                                dynamic="\n".join(text for _name, text in parts if text), tool_catalog=catalog,
                                deployment_context="# 当前部署\n- v1", dynamic_parts=parts)


def test_segment_freeze_keeps_frozen_bytes_and_reports_only_line_changes():
    key = ("owner", "thread-1", 0, "profile", ("openai_compatible", "native"), "default", None)
    first = _sections()
    assert freeze_segment_stable_sections(key, first) is first
    drifted = _sections(skill_index="- b\n- a\n- c", catalog="# Tools\n- y", files="# Prompt File: p\nv1")
    drifted = replace(drifted, deployment_context="# 当前部署\n- v2")
    reused = freeze_segment_stable_sections(key, drifted)
    assert (reused.system_prompt, reused.owner_scope, reused.dynamic, reused.tool_catalog, reused.dynamic_parts) == (
        first.system_prompt, first.owner_scope, first.dynamic, first.tool_catalog, first.dynamic_parts)
    assert reused.deployment_context == "# 当前部署\n- v2", "部署事实只在动态尾巴，始终取本次值"
    updates = reused.catalog_updates
    assert updates.startswith("# Catalog Updates")
    assert "+ - c" in updates and "- - x" in updates and "+ - y" in updates
    assert "- - a" not in updates and "+ - a" not in updates, "仅顺序变化不产生说明"
    # 回到冻结状态：发一次“已不再适用”清掉过期说明，之后不再重复。
    back = freeze_segment_stable_sections(key, _sections())
    assert "此前列出的变化已不再适用" in back.catalog_updates
    assert freeze_segment_stable_sections(key, _sections()).catalog_updates == ""
    # 有意修改（提示文件/系统指令）立即整体采用并重新冻结。
    edited = _sections(files="# Prompt File: p\nv2")
    assert freeze_segment_stable_sections(key, edited) is edited
    assert freeze_segment_stable_sections(key, _sections(system="SYS2")).system_prompt == "SYS2"
    # 无线程键沿用逐 run 语义。
    assert freeze_segment_stable_sections(None, drifted) is drifted


def test_segment_freeze_budget_and_bound(monkeypatch):
    key = ("owner", "thread-2", 0, "p", ("b", "native"), "default", None)
    freeze_segment_stable_sections(key, _sections())
    huge = "\n".join(f"- skill-{index} " + "说明" * 20 for index in range(400))
    updates = freeze_segment_stable_sections(key, _sections(skill_index=huge)).catalog_updates
    assert len(updates) <= CATALOG_UPDATES_MAX_CHARS + 200
    assert "Skill/方法索引: 新增 400 行，删除 2 行" in updates
    monkeypatch.setattr(prompt_builder, "_SEGMENT_FREEZE_MAX_ENTRIES", 3)
    for index in range(6):
        freeze_segment_stable_sections(("owner", f"t{index}", 0, "p", ("b", "native"), "default", None), _sections())
    assert len(prompt_builder._SEGMENT_FREEZE) == 3


# ---- 4. 多轮 tool_search：加载过的工具跨回合不丢、不重排，system 不变 -------------------------------------------


# LLM: 只按结构化标记出招：SIM-SEARCH 回合先 tool_search 找回收起的 schedule、再调用它、最后答复；其余回合沿父类脚本。
# 类用途: 在缓存模拟场景里加一轮真实 tool_search 加载。
class _SearchScenarioWire(CacheScenarioWire):
    def _script_for(self, marker: str, tool_calls_done: int) -> dict:
        if marker.startswith("SIM-SEARCH"):
            steps = ({"tool": "tool_search", "arguments": {"query": "schedule 定时任务", "limit": 3}},
                     {"tool": "schedule", "arguments": {"action": "list"}})
            return steps[tool_calls_done] if tool_calls_done < len(steps) else {"text": "SIM-SEARCH-DONE 没有定时任务。"}
        return super()._script_for(marker, tool_calls_done)


@pytest.mark.parametrize("owner", sorted(_OWNERS))
def test_tool_search_load_is_sticky_across_turns_and_system_stays_identical(tmp_path, monkeypatch, owner):
    from agent_py_agent.agent.core import SimpleAgent

    config = _agent_config(tmp_path, model_reasoning_effort="max", **_OWNERS[owner])
    config = replace(config, api_base="https://api.deepseek.com/v1", model_name="deepseek-v4-flash")
    agent = SimpleAgent(config, tmp_path / "root")
    _select_scripted_model(agent, config)
    simulator = PrefixCacheSimulator()
    scenario = _SearchScenarioWire(simulator)
    _route_through_gateway(monkeypatch, scenario)
    chain = RealChain(agent, _ready_gateway_paths(agent), scenario, {}, scheduler=None)
    chain.open_session("SIM")
    diagnostics = _capture_diagnostics(monkeypatch)
    starts = []
    for prompt in ("SIM-TURN1 第一条：看一下工作区。", "SIM-SEARCH 第二条：现在有哪些定时任务？",
                   "SIM-TURN3 第三条：再看一次。", "SIM-TURN4 第四条：最后确认。"):
        starts.append(len(simulator.calls))
        chain.ask("SIM", prompt)
    surfaces = [_surface(payload) for payload in scenario.payloads]
    assert [system for system, _tools in surfaces] == [surfaces[0][0]] * len(surfaces), "tool_search 不改 system 字节"
    names = [[row["function"]["name"] for row in json.loads(tools)] for _system, tools in surfaces]
    assert "schedule" not in names[starts[1]] and "schedule" in names[starts[2]], names
    # 同一回合内：未钉住的供应商只能在搜索之后的下一次请求追加一次（追加在末尾，前缀里旧工具顺序不变）。
    changes = [index for index in range(1, len(surfaces)) if surfaces[index][1] != surfaces[index - 1][1]]
    assert len(changes) == 1, (changes, names)
    before, after = names[changes[0] - 1], names[changes[0]]
    assert after[:len(before)] == before and "schedule" in after[len(before):], (before, after)
    # 跨回合：之后各轮首调沿用加载后的同一工具表，不丢、不重排；首调命中保持。
    assert surfaces[starts[2]][1] == surfaces[starts[2] - 1][1] == surfaces[starts[3]][1]
    for index in starts[1:]:
        record = simulator.calls[index]
        assert record.hit_tokens >= CROSS_TURN_HIT_FLOOR * record.prompt_tokens, (index, record)
    assert all("system_changed" not in row["changes"] for row in diagnostics), diagnostics
    assert [position for position, row in enumerate(diagnostics) if "tools_changed" in row["changes"]] == changes


# ---- 5. 真实方法目录：脚本新增、监控（定时任务徽标）删除只进变化说明，固定前缀不变 --------------------------------


# 类用途: 用真实方法描述符（已保存脚本/工作流 + 已提交监控徽标）和真实方法目录渲染器构造 Skill/方法索引。
class _MethodCatalogRouter:
    def __init__(self, home):
        self.home = home

    def render_skill_metadata_index(self, **_options):
        from agent_py_agent.agent.assets import workspace_assets as wa
        from agent_py_agent.agent.capability import decision_candidates
        from agent_py_agent.agent.capability.method_tree import render_method_catalog
        from agent_py_agent.agent.capability.router import (
            _APPROX_BYTES_PER_TOKEN,
            _SKILL_METADATA_HEADER,
            _SKILL_USAGE_INSTRUCTIONS,
        )

        rows = list(decision_candidates._stored_method_descriptors(self.home))
        rows.extend({**row, "source_scope": "owner"} for row in wa.committed_monitor_badges(self.home, allow_stale=True))
        return render_method_catalog(rows, skill_usage_instructions=_SKILL_USAGE_INSTRUCTIONS,
                                     skill_header=_SKILL_METADATA_HEADER, bytes_per_token=_APPROX_BYTES_PER_TOKEN)["text"]


def test_real_method_catalog_changes_stay_out_of_the_frozen_prefix(tmp_path):
    from agent_py_agent.agent.assets import workspace_assets as wa
    from agent_py_agent.agent.assets.descriptor import AssetDescriptor
    from agent_py_agent.agent.assets.script_store import ScriptStore
    from agent_py_agent.agent.prompting_parts.builder import (
        PromptBuilder,
        PromptBuildRequest,
        ToolSections,
    )
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.tests.test_rf_w5_stable_prompt_prefix import _await_refresh_idle

    home = (tmp_path / "owner").absolute()
    (home / "data" / "monitors").mkdir(parents=True)
    ScriptStore(home).save_script(AssetDescriptor("collect", "script", "collect"), "print('x')\n")
    _await_refresh_idle()
    monitors = tuple({"id": f"watch-{index}", "kind": "monitor", "name": f"watch-{index}", "summary": "盯价",
                      "enabled": True, "metadata": {"alias": f"盯价{index}"}, "refs": {"scripts": ["collect"]}}
                     for index in range(3))
    wa._remember_catalog(home, "monitor", wa._monitor_catalog_stamp(home), monitors)
    builder = PromptBuilder(AgentConfig(prompt_files=[]), tmp_path)
    builder.capability_router = _MethodCatalogRouter(home)
    request = PromptBuildRequest(user_prompt="整理今天的数据", memories=[], workspace_context_override="cwd: /work",
                                 tools=ToolSections(native_tool_use=True, tool_catalog_section="# Tools\n- scripts"))
    key = (str(home), "thread-c4", 0, "profile", ("openai_compatible", "native"), "default", None)

    def turn(user_prompt):
        fresh = builder.prepare_stable_sections(replace(request, user_prompt=user_prompt))
        sections = freeze_segment_stable_sections(key, fresh)
        rendered = builder.build(request=replace(request, user_prompt=user_prompt, stable_sections=sections))
        return fresh, sections, prompt_cache_layout(rendered)

    fresh1, _sections1, layout1 = turn("第一轮")
    assert "⏰" in fresh1.dynamic and "collect" in fresh1.dynamic
    # 回合之间：删掉全部监控（定时任务）并新增一个脚本 —— 正是线上 10:54→10:56 那一轮的形态。
    wa._remember_catalog(home, "monitor", wa._monitor_catalog_stamp(home), ())
    ScriptStore(home).save_script(AssetDescriptor("report", "script", "report"), "print('y')\n")
    _await_refresh_idle()
    fresh2, sections2, layout2 = turn("第二轮")
    assert fresh2.dynamic != fresh1.dynamic, "前提：真实方法目录确实随库存变化"
    assert layout2.stable_prefix == layout1.stable_prefix, "冻结段内固定前缀逐字节不变"
    assert dict(layout2.stable_components) == dict(layout1.stable_components)
    updates = dict(layout2.volatile_sections)["prompt.catalog_updates"]
    assert updates == sections2.catalog_updates and "report" in updates and "⏰" in updates
    assert "prompt.catalog_updates" not in dict(layout1.volatile_sections)


# ---- 5. 暖段判定：只认线程当前 Compact 代已发生过的模型调用 --------------------------------------------------


# LLM: 真实 Gateway 回合写入的 model_context_usage 按 Compact 代围栏；推进 Compact 代（等同 Compact 提交后的首个 run）
#   或没有会话历史种子都必须回到冷段，软预载照旧直接展示（Compact 边界本就并入待定工具）。
# 函数用途: 钉住回合边界预载“暖段才暂缓”的判定，避免 Compact 后首个 run 把预载错误地推迟一整代。
@pytest.mark.parametrize("owner", sorted(_OWNERS))
def test_warm_segment_requires_a_model_call_in_the_current_compact_generation(tmp_path, monkeypatch, owner):
    from agent_py_agent.agent.agent_core.runtime.loop_support import _warm_provider_segment
    from agent_py_agent.agent.conversation.models import ConversationHistorySeed

    chain, _simulator, _scenario = _environment(tmp_path, monkeypatch, owner)
    store = chain.agent.conversation_store
    thread_id = chain.threads["SIM"]
    seeded = SimpleNamespace(conversation_history_seed=ConversationHistorySeed(),
                             task_attributes={"conversation_thread_id": thread_id})
    assert not _warm_provider_segment(chain.agent, seeded), "新线程尚无模型调用：冷段"
    chain.ask("SIM", _PROMPTS[0])
    assert _warm_provider_segment(chain.agent, seeded), "同一 Compact 代已有模型调用：暖段"
    unseeded = SimpleNamespace(conversation_history_seed=None, task_attributes=seeded.task_attributes)
    assert not _warm_provider_segment(chain.agent, unseeded), "没有会话历史种子：冷段"
    store.threads.update_atomic(thread_id, lambda row: replace(row, compact_generation=row.compact_generation + 1))
    assert not _warm_provider_segment(chain.agent, seeded), "Compact 代推进后首个 run：冷段"


# ---- 6. Skill/方法索引渲染方式改变不是库存漂移 ---------------------------------------------------------------


# LLM: 选择模式发现说明、故障降级说明与正常索引之间切换必须整体采用本次新段（不沿用冻结字节、不出变化说明）；
#   同为正常索引时行级差异仍按漂移沿用冻结字节。
# 函数用途: 钉住冻结段只把同一渲染方式下的索引差异当库存漂移。
def test_segment_freeze_adopts_skill_index_rendering_mode_changes():
    key = ("owner", "thread-mode", 0, "profile", ("openai_compatible", "native"), "default", None)
    selection = _sections(skill_index=prompt_builder._SKILL_DISCOVERY_NOTE)
    index = _sections(skill_index="- method-001\n- method-059")
    degraded = _sections(skill_index=prompt_builder._SKILL_CATALOG_DEGRADED)
    assert freeze_segment_stable_sections(key, selection) is selection
    assert freeze_segment_stable_sections(key, index) is index, "选择模式 → 正常索引：整体采用完整索引"
    drifted = _sections(skill_index="- method-001\n- method-059\n- method-060")
    kept = freeze_segment_stable_sections(key, drifted)
    assert kept.dynamic == index.dynamic and "+ - method-060" in kept.catalog_updates, "同为正常索引仍按漂移冻结"
    assert freeze_segment_stable_sections(key, selection) is selection, "正常索引 → 选择模式：整体采用发现说明"
    assert freeze_segment_stable_sections(key, degraded) is degraded
    assert freeze_segment_stable_sections(key, drifted) is drifted, "故障降级 → 恢复：整体采用完整索引"


# LLM: 真实 PromptBuilder + 真实方法目录：同一缓存段首个 run 是选择模式（Gateway 决策选中名卡），之后 Compact 拒绝选择的
#   重试 run 必须看到完整索引（线上 CI shard 3 的 test_compact_rejects_then_never_revives_display… 即此形态）；
#   之后同为完整索引的库存变化继续冻结字节、只进动态尾巴。
# 函数用途: 端到端钉住选择模式与完整索引的切换不会把完整索引挤进超预算变化说明。
def test_real_builder_selection_then_full_index_in_one_segment(tmp_path):
    from agent_py_agent.agent.assets import workspace_assets as wa
    from agent_py_agent.agent.assets.descriptor import AssetDescriptor
    from agent_py_agent.agent.assets.script_store import ScriptStore
    from agent_py_agent.agent.prompting_parts.builder import (
        PromptBuilder,
        PromptBuildRequest,
        ToolSections,
    )
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.tests.test_rf_w5_stable_prompt_prefix import _await_refresh_idle

    home = (tmp_path / "owner").absolute()
    (home / "data" / "monitors").mkdir(parents=True)
    ScriptStore(home).save_script(AssetDescriptor("collect", "script", "collect"), "print('x')\n")
    _await_refresh_idle()
    wa._remember_catalog(home, "monitor", wa._monitor_catalog_stamp(home), ())  # 已提交的空监控目录（非冷态）
    builder = PromptBuilder(AgentConfig(prompt_files=[]), tmp_path)
    builder.capability_router = _MethodCatalogRouter(home)
    key = (str(home), "thread-mode", 0, "profile", ("openai_compatible", "native"), "default", None)

    def turn(selected):
        request = PromptBuildRequest(user_prompt="核对来源", memories=[], workspace_context_override="cwd: /work",
                                     tools=ToolSections(native_tool_use=True, tool_catalog_section="# Tools\n- scripts",
                                                        selected_skill_ids=selected))
        sections = freeze_segment_stable_sections(key, builder.prepare_stable_sections(request))
        return sections, prompt_cache_layout(builder.build(request=replace(request, stable_sections=sections)))

    _selected, layout1 = turn(("owner:collect",))
    assert "# Skill Discovery" in layout1.stable_prefix and "collect" not in layout1.stable_prefix
    sections2, layout2 = turn(None)
    assert "collect" in layout2.stable_prefix and "# Skill Discovery" not in layout2.stable_prefix
    assert sections2.catalog_updates == "" and "prompt.catalog_updates" not in dict(layout2.volatile_sections)
    ScriptStore(home).save_script(AssetDescriptor("report", "script", "report"), "print('y')\n")
    _await_refresh_idle()
    sections3, layout3 = turn(None)
    assert layout3.stable_prefix == layout2.stable_prefix, "同为完整索引的库存变化仍冻结固定前缀"
    assert "report" in sections3.catalog_updates
