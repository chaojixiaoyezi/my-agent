# LLM: 默认收起与后台授权闭包独立；回归只断言本快照工具，不授予额外能力或调用外部模型。
# 模块用途: 验证前台默认折叠、后台按需发现及盲调用恢复。
from __future__ import annotations

"""按工具声明、始终生效的默认收起合同单测。

又大又少用的工具在自己的 ToolModelHints 里声明 default_deferred + deferred_summary。前台回合不再发它们的
原生 Schema，目录末尾留“名字：一句用途”的索引，tool_search 一步找回。
无 tool_search 的叶子不收起；有发现入口的 allowed_tools 也支持展示投影。
"""

import json
from dataclasses import replace

import pytest

from agent_py_agent.agent.conversation.background_tool_policy import (
    BACKGROUND_CONTINUATION_REQUIRED_TOOLS,
)
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.tooling.models import (
    TOOL_DISCOVERY_ENTRY_NAMES,
    ToolInvocationContext,
    ToolModelHints,
)
from agent_py_agent.agent.tooling.registry import _declared_deferred_names

# 第一阶段按近 30 天生产调用频率和风险定的名单；新增声明时同步这里和 DESIGN_LEDGER 的理由。
# audit_records 不收起：IM 用户自查“发消息报错/没回复”靠它，真实验收里收起后模型没去搜索（I6），改前对照直接调用成功。
# 第二阶段（toolfold）：按生产近 3 天 + 评测 90 次运行的“双零使用”再收 6 个管理/通道类工具；
# 既有合同“递归代理和持续目标控制属于主链、orchestration/goal 默认直出”不动（create_goal、update_goal、
# cancel_subagents 保持直出），生产在用的 terminal_session、read_artifact、session_search、process_session 等同样保持直出。
DECLARED = {
    "asset_delivery", "audit_group_invoke_asset", "audit_group_query",
    "admin_controls", "cancel_session_task", "compact_policy", "gateway_status",
    "manage_models", "memory_search", "remember", "package_build", "package_install",
    "remote_agent_push", "restart_gateway", "runtime_governance", "schedule",
    "scripts", "send_message", "notify_people", "send_session_message", "skill_feedback", "skill_summarize", "stop_named_work", "update_persona",
    "create_session_task", "get_session_task", "list_owner_sessions",
    "user_config", "workflows", "feishu_cloud", "feishu_auth", "channel_messages", "skill_transfer", "tool_program",
    "manage_handoff_board", "manage_requirement_provenance",
}

# 后台闭包不再替前台豁免工具声明，实际声明收起集合与原授权闭包相互独立。
DEFERRED_EFFECTIVE = DECLARED


# 业务动作按 ActionSpec 逐个注册为 business_<action>，全部声明默认收起（HANDOFF_LOCAL_FIX_5）；名单随就绪动作变化，按前缀钉住。
def _declared(names) -> set[str]:
    return DECLARED | {name for name in names if name.startswith("business_")}


def _agent(tmp_path, **overrides) -> SimpleAgent:
    cfg = AgentConfig(enable_tools=True, enable_subagents=True, memory_path=str(tmp_path / "m.jsonl"), **overrides)
    return SimpleAgent(cfg, str(tmp_path))


def _visible(agent, **kwargs) -> set[str]:
    return {spec.name for spec in agent.tools.model_visible_specs(**kwargs)}


# LLM: 以本轮实际可用集合断言前台折叠；后台候选不再构成前台常驻豁免。
# 函数用途: 验证默认折叠及每个工具仍有准确用途索引。
def test_declared_tools_leave_the_native_surface_and_get_a_compact_index(tmp_path):
    agent = _agent(tmp_path)
    visible = _visible(agent)
    assert visible.isdisjoint(DEFERRED_EFFECTIVE)
    # 不可用或未注册项仍按原快照排除，后台允许集合不改变前台折叠。
    available = set(agent.tools.runtime_snapshot().available_tool_names)
    assert not ((DECLARED & BACKGROUND_CONTINUATION_REQUIRED_TOOLS) & available & visible)
    assert TOOL_DISCOVERY_ENTRY_NAMES & set(agent.tools.tools) <= visible
    assert {"read_file", "write_file", "run_command", "create_subagents"} <= visible
    assert "remember" in available and "remember" not in visible
    section = agent.tools.render_catalog_section()
    index = section.split("默认收起的工具", 1)[1]
    available = set(agent.tools.runtime_snapshot().available_tool_names)
    for name in sorted(DEFERRED_EFFECTIVE & available):
        summary = agent.tools.tools[name].model_spec.hints.deferred_summary
        assert f"\n  - {name}：{summary}" in index
    names_line = section.split("默认收起的工具", 1)[0].rsplit("⊞", 1)[1]
    assert "user_config" not in names_line, "声明收起的工具只在索引里出现一次，不重复进名字串"


def test_declared_set_is_pinned_and_every_summary_is_short(tmp_path):
    agent = _agent(tmp_path)
    declared = {name for name, tool in agent.tools.tools.items() if tool.model_spec.hints.default_deferred}
    # 部分会话工具按可见性条件注册；
    # 固定集合只钉“测试环境实际注册”的子集，未注册工具的标记由产品代码各自用例覆盖。
    assert declared == _declared(agent.tools.tools) & set(agent.tools.tools)
    assert not declared & TOOL_DISCOVERY_ENTRY_NAMES
    for name in declared:
        assert 0 < len(agent.tools.tools[name].model_spec.hints.deferred_summary) <= 60, name


def test_tool_search_loads_a_declared_tool_for_the_next_call(tmp_path):
    agent = _agent(tmp_path)
    result = agent.tools.tools["tool_search"].execute({"query": "manage_models", "limit": 3})
    loaded = result.result_envelope["tool_search"]["loaded_tool_names"]
    assert loaded[0] == "manage_models"
    payload = json.loads(result.output)
    assert payload["tools"][0]["input_schema"]["properties"], "搜索结果带完整参数 Schema"
    assert "manage_models" in _visible(agent, loaded_tool_names=set(loaded))


@pytest.mark.parametrize(("query", "tool"), [
    ("记住项目知识", "remember"),
    ("帮我换个模型", "manage_models"),
    ("帮我配置一个向量模型", "manage_models"),
    ("改一下配置项", "user_config"),
    ("明天早上提醒我", "schedule"),
    ("重启网关", "restart_gateway"),
    ("gateway 状态", "gateway_status"),
    ("关闭某个用户的决策模型", "admin_controls"),
    # package_build / package_install 进了后台续跑必需集合（learnpack 第 8 步，用户定方案 A），始终直出，不在收起索引里搜。
    ("把这次的做法总结成内部技能", "skill_summarize"),
])
def test_natural_requests_find_each_declared_tool(tmp_path, query, tool):
    agent = _agent(tmp_path)
    hits = [spec.name for spec in agent.tools.search_deferred_specs(query, limit=5)]
    assert tool in hits


@pytest.mark.parametrize("provider,kind,owner", [("local", "main", "main"), ("feishu", "user", "ou_fixture")])
def test_skill_feedback_discovery_preserves_owner_grants(tmp_path, provider, kind, owner):
    from agent_py_agent.tests._tool_runtime_harness import canonical_test_call

    agent = _agent(tmp_path, my_agent_home=str(tmp_path / "home"), my_agent_owner_provider=provider,
                   my_agent_owner_kind=kind, my_agent_owner_id=owner, execution_mode="local_unmanaged")
    registry = agent.tools
    snapshot = registry.runtime_snapshot(run_id="skill-discovery")
    visible = _visible(agent, runtime_snapshot=snapshot)
    assert {"audit_records", "skill_search"} <= visible
    assert "skill_feedback" not in visible
    assert "skill_feedback" in {s.name for s in registry.search_deferred_specs("自学技能反馈", runtime_snapshot=snapshot)}
    call = canonical_test_call(snapshot, "tool_search", {"names": ["skill_feedback"]})
    result = registry.execute_tool(call, runtime_snapshot=snapshot, write_boundary=None).result
    assert result.status == "succeeded", (result.error_code, result.output)
    feedback = json.loads(result.output)["tools"][0]
    assert feedback["name"] == "skill_feedback"
    assert feedback["input_schema"] == snapshot.runtime("skill_feedback").model_spec.input_schema
    loaded = json.loads(result.output)["loaded_for_next_model_call"]
    assert loaded == ["skill_feedback"]
    assert "skill_feedback" in _visible(agent, runtime_snapshot=snapshot, loaded_tool_names=set(loaded))
    assert _visible(agent, allowed_tools=["skill_feedback"]) == {"skill_feedback"}
    assert _visible(agent, allowed_tools=["tool_search:catalog", "skill_feedback"]) == {"tool_search", "skill_feedback"}
    assert _visible(agent, allowed_tools=["skill_search"], loaded_tool_names={"skill_feedback"}) == {"skill_search"}


def test_explicit_allowed_tools_stay_fully_visible(tmp_path):
    agent = _agent(tmp_path)
    assert _visible(agent, allowed_tools=["user_config", "read_file"]) == {"user_config", "read_file"}


def test_declared_deferral_needs_an_available_visible_tool_search(tmp_path):
    agent = _agent(tmp_path)
    snapshot = agent.tools.runtime_snapshot()
    assert _declared_deferred_names(snapshot, []) == frozenset(
        _declared(snapshot.available_tool_names) & snapshot.available_tool_names
    )
    assert _declared_deferred_names(snapshot, ["system"]) == frozenset(), "tool_search 被类别收起时不再额外收起"
    runtimes = tuple(runtime for runtime in snapshot.runtimes if runtime.model_spec.name != "tool_search")
    without_search = replace(snapshot, runtimes=runtimes, snapshot_hash="",
                             available_tool_names=frozenset(runtime.model_spec.name for runtime in runtimes))
    assert _declared_deferred_names(without_search, []) == frozenset()


def test_decision_projection_and_declared_deferral_merge(tmp_path):
    agent = _agent(tmp_path)
    base = agent.tools.runtime_snapshot()
    projected = replace(base, presentation_deferred_names=frozenset({"session_search"}),
                        presentation_shortlist_names=frozenset({"read_file"}))
    visible = _visible(agent, runtime_snapshot=projected)
    assert "session_search" not in visible and visible.isdisjoint(DEFERRED_EFFECTIVE)
    searchable = {spec.name for spec in agent.tools.search_deferred_specs("session_search", runtime_snapshot=projected)}
    assert "session_search" in searchable
    section = agent.tools.render_catalog_section(runtime_snapshot=projected)
    assert "本轮未列短名单" in section or "本轮提示" in section
    assert "\n  - user_config：" in section, "短名单不裁剪声明收起的索引"


def test_hint_requires_a_summary_when_declared():
    with pytest.raises(ValueError):
        ToolModelHints(default_deferred=True)
    with pytest.raises(ValueError):
        ToolModelHints(default_deferred="yes", deferred_summary="x")
    assert ToolModelHints(default_deferred=True, deferred_summary="  查东西  ").deferred_summary == "查东西"
    assert ToolModelHints().deferred_summary == ""


def test_discovery_entry_stays_direct_even_if_it_declares_deferral(tmp_path):
    agent = _agent(tmp_path)
    search_tool = agent.tools.tools["tool_search"]
    spec = search_tool.model_spec
    search_tool.model_spec = replace(spec, hints=replace(spec.hints, default_deferred=True, deferred_summary="搜索工具"))
    assert "tool_search" in _visible(agent)
    assert "tool_search" not in _declared_deferred_names(agent.tools.runtime_snapshot(), [])


# LLM: 目录帮助只指向规范catalog，不恢复独立list_tools模型入口。
# 函数用途: 检查折叠提示的完整目录指引和格式。
def test_index_without_other_folded_names_has_no_dangling_name_list(tmp_path):
    agent = _agent(tmp_path, tool_catalog_deferred_categories=[])
    section = agent.tools.render_catalog_section()
    assert "也可用 tool_search(action=catalog) 查看完整清单。\n  默认收起的工具" in section
    assert "完整清单：" not in section


def test_semantic_document_only_grows_for_tools_with_a_summary(tmp_path):
    from agent_py_agent.agent.tooling.models import _tool_semantic_document

    agent = _agent(tmp_path)
    assert "summary:" not in _tool_semantic_document(agent.tools.tools["read_file"].model_spec)
    schedule = agent.tools.tools["schedule"].model_spec
    assert _tool_semantic_document(schedule).endswith("summary: " + schedule.hints.deferred_summary)


@pytest.mark.parametrize("broken", ["unavailable", "hidden"])
def test_declared_deferral_backs_off_when_tool_search_is_unusable(tmp_path, broken):
    from agent_py_agent.agent.tooling.models import ToolAvailability, ToolExposure

    agent = _agent(tmp_path)
    snapshot = agent.tools.runtime_snapshot()
    damaged = {
        "unavailable": {"availability": ToolAvailability(False, "TOOL_UNAVAILABLE", "test")},
        "hidden": {"exposure": ToolExposure(model_visible=False)},
    }[broken]
    runtimes = tuple(replace(runtime, **damaged) if runtime.model_spec.name == "tool_search" else runtime
                     for runtime in snapshot.runtimes)
    assert _declared_deferred_names(replace(snapshot, runtimes=runtimes, snapshot_hash=""), []) == frozenset()


# LLM: 带 tool_search 的白名单仍可按需展示，执行/发现授权闭包不变。
# 函数用途: 验证显式授权不会强制所有重工具常驻。
def test_explicit_allowed_tools_catalog_supports_declared_index_with_search(tmp_path):
    agent = _agent(tmp_path)
    section = agent.tools.render_catalog_section(allowed_tools=["user_config", "read_file", "tool_search"])
    assert "默认收起的工具" in section
    assert [spec.name for spec in agent.tools.search_deferred_specs(
        "user_config", allowed_tools=["user_config", "tool_search"])] == ["user_config"]


# 函数用途: 造一条工具归档记录（只含兜底会读的结构化字段）。
def _failed_record(tool="manage_models", stage="validation", error_code="", ok=False):
    return {"tool": tool, "ok": ok, "error_code": error_code,
            "tool_execution": {"failure_stage": stage, "handler_executed": False}}


# 函数用途: 用真实注册表和本快照跑一次盲调兜底，返回（提示, 下一次请求的临时可见名单）。
def _blind_call(agent, record=None, loaded=()):
    from types import SimpleNamespace

    from agent_py_agent.agent.agent_core.tool_loop.deferred_schema_reload import (
        reload_schema_after_blind_call,
    )

    params = SimpleNamespace(tool_runtime_snapshot=agent.tools.runtime_snapshot(), allowed_tools=None,
                             loaded_tool_names=set(loaded))
    return reload_schema_after_blind_call(agent, params, record or _failed_record()), params.loaded_tool_names


def test_blind_call_validation_failure_loads_the_schema_for_the_next_request(tmp_path):
    agent = _agent(tmp_path)
    hint, loaded = _blind_call(agent)
    assert loaded == {"manage_models"}
    assert hint.startswith("\n[tool-schema-loaded] manage_models ")
    assert "manage_models" in _visible(agent, loaded_tool_names=loaded)


@pytest.mark.parametrize("case", [
    ("manage_models", True, "validation"),
    ("manage_models", False, "execution"),
    ("audit_records", False, "validation"),
    ("read_file", False, "validation"),
    ("no_such_tool", False, "validation"),
])
def test_blind_call_reload_only_for_declared_deferral_validation_failures(tmp_path, case):
    tool, ok, stage = case
    agent = _agent(tmp_path)
    assert _blind_call(agent, _failed_record(tool, stage, ok=ok)) == ("", set())


def test_blind_call_already_loaded_is_left_alone(tmp_path):
    agent = _agent(tmp_path)
    assert _blind_call(agent, loaded={"manage_models"}) == ("", {"manage_models"})


@pytest.mark.parametrize(("stage", "error_code", "reloads"), [
    ("execution", "TOOL_INVALID_ARGUMENTS", True),
    ("execution", "TOOL_PARAMETER_REQUIRED", True),
    ("execution", "TOOL_TIMEOUT", False),
    ("execution", "NO_SUCH_ERROR_CODE", False),
])
def test_handler_side_argument_errors_also_reload_the_schema(tmp_path, stage, error_code, reloads):
    agent = _agent(tmp_path)
    hint, loaded = _blind_call(agent, _failed_record("user_config", stage, error_code))
    assert (loaded == {"user_config"}) is reloads
    assert bool(hint) is reloads


# LLM: 闭包仅保证可执行/可发现，前台包和人格工具遵守自己的默认折叠声明。
# 函数用途: 防止后台工具豁免表再次泄漏进前台 Schema。
def test_continuation_required_tools_do_not_override_foreground_deferral(tmp_path):
    agent = _agent(tmp_path)
    visible = _visible(agent)
    assert {"skill_search", "run_command"} <= visible
    assert "remember" in BACKGROUND_CONTINUATION_REQUIRED_TOOLS and "remember" not in visible
    assert {"update_persona", "package_build", "package_install", "user_config", "schedule", "manage_models"}.isdisjoint(visible)
    assert {"update_persona", "package_build", "package_install"} <= BACKGROUND_CONTINUATION_REQUIRED_TOOLS


# 本批（toolfold）新收起的工具：每个都要能被 tool_search 一步找回（各自一条断言）。
# 主会话默认可用 memory_search；会话类工具仍按管理员开关和快照可用性核验。
# LLM: 现在后台闭包中的默认折叠项也必须能精确发现，不能因为前台收起来就失去能力。
# 函数用途: 逐个找回本批声明工具并验证加载后可见。
def test_tool_search_finds_each_newly_declared_tool(tmp_path):
    new_names = {
        "cancel_session_task", "memory_search",
        "send_message", "send_session_message", "stop_named_work",
    }
    agent = _agent(tmp_path)
    available = set(agent.tools.runtime_snapshot().available_tool_names)
    registered = sorted(new_names & available)
    assert "memory_search" in registered
    assert registered, f"本批新工具在测试环境应至少可用一个：{sorted(new_names & set(agent.tools.tools))}"
    for name in registered:
        result = agent.tools.tools["tool_search"].execute({"query": name, "limit": 3})
        loaded = result.result_envelope["tool_search"]["loaded_tool_names"]
        assert name in loaded, f"{name} 应能被 tool_search 一步找回"
        assert name in _visible(agent, loaded_tool_names=set(loaded))


@pytest.mark.parametrize("owner", ["local/main", "feishu/user"])
def test_remember_discovery_keeps_scoped_schema_and_admin_boundary(tmp_path, owner):
    options = {} if owner == "local/main" else dict(
        my_agent_owner_provider="feishu", my_agent_owner_kind="user", my_agent_owner_id="ou_synthetic",
    )
    agent = _agent(tmp_path, my_agent_home=str(tmp_path / "home"), **options)
    snapshot = agent.tools.runtime_snapshot()
    admin = {"admin_controls", "gateway_status", "restart_gateway", "runtime_governance"}
    visible = _visible(agent, runtime_snapshot=snapshot)
    assert admin.isdisjoint(visible)
    assert admin & snapshot.available_tool_names == (admin if owner == "local/main" else set())
    assert "remember" not in visible
    search = agent.tools.tools["tool_search"]
    context = ToolInvocationContext(snapshot)
    result = search.execute_scoped({"names": ["remember"]}, context)
    assert result.ok and result.result_envelope["tool_search"]["loaded_tool_names"] == ["remember"]
    schema = snapshot.runtime("remember").model_spec.input_schema
    assert json.loads(result.output)["tools"][0]["input_schema"] == schema
    assert "remember" in _visible(agent, runtime_snapshot=snapshot, loaded_tool_names={"remember"})
    detail = search.execute_scoped({"schema_request": {"name": "remember", "pointer": "/properties/scope"}}, context)
    assert detail.ok and json.loads(detail.result_envelope["tool_schema_detail"]["fragment"]) == schema["properties"]["scope"]
    assert _visible(agent, allowed_tools=["remember"]) == {"remember"}
    assert _visible(agent, allowed_tools=["remember", "tool_search", "tool_search:catalog"]) == {"remember", "tool_search"}
    assert "remember" not in _visible(agent, allowed_tools=["tool_search"], loaded_tool_names={"remember"})
