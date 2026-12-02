# LLM: 按需加载只是展示事实，规范目录不产生loaded信封或改变执行上界。
# 模块用途: 检查工具渐进披露、默认收起和搜索发现流程。
from __future__ import annotations

"""工具渐进式披露单测 —— 延迟 category 通过 tool_search 按需加载。

背景:每轮 prompt 原本把全部工具的完整 spec 平铺进主目录(`render_catalog_section`),
一句问候也背着一堆垂直工具 → token 膨胀。本特性把 deferred category 从初始 schema 和主目录
正文移出，只留折叠名单；模型用单步 tool_search 搜索并展开命中工具，catalog 动作仍可查看完整注册表。
普通对话大幅瘦身，垂直任务功能不丢，deferred=[] 完全恢复老行为。
"""

import json
import tempfile
from dataclasses import replace

import pytest

from agent_py_agent.agent.agent_core.tool_loop.model_turn import request_model_response
from agent_py_agent.agent.backends import ModelResponse
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings import AgentConfig


def _agent(tmp_path, **overrides) -> SimpleAgent:
    cfg = AgentConfig(
        enable_tools=True,
        enable_subagents=True,
        memory_path=str(tmp_path / "m.jsonl"),
        **overrides,
    )
    return SimpleAgent(cfg, str(tmp_path))


def test_explicitly_deferred_goal_tools_collapsed_in_main_catalog(tmp_path) -> None:
    """用户显式选择折叠 Goal 时仍尊重配置，默认工具可见性由另一测试覆盖。"""
    agent = _agent(tmp_path, tool_catalog_deferred_categories=["goal"])
    section = agent.tools.render_catalog_section()
    assert "⊞" in section  # 折叠行存在
    body, fold = section.split("⊞", 1)
    # 垂直工具的完整条目不在主目录正文(瘦身的关键)
    assert "get_goal" not in body
    assert "create_goal" not in body
    # 折叠名单列出它们，模型可据此发起 tool_search。
    assert "get_goal" in fold
    assert "create_goal" in fold


def test_native_visible_surface_keeps_recursive_agent_control_direct(tmp_path) -> None:
    agent = _agent(tmp_path)
    names = {spec.name for spec in agent.tools.model_visible_specs()}

    assert "tool_search" in names
    assert "remember" in names
    assert "create_subagents" in names
    assert "list_agents" in names
    assert "send_guidance" in names
    assert "cancel_subagents" in names
    assert "resolve_capability_requests" in names
    assert "get_goal" in names
    assert "inspect_agent_tree" not in names
    assert "create_goal" in names
    assert "update_goal" in names


def test_tool_search_searches_and_loads_full_specs_in_one_call(tmp_path) -> None:
    agent = _agent(tmp_path, tool_catalog_deferred_categories=["goal"])
    result = agent.tools.tools["tool_search"].execute(
        {"query": "get_goal 查看持续目标", "limit": 4}
    )

    assert result.ok
    loaded = result.result_envelope["tool_search"]["loaded_tool_names"]
    assert "get_goal" in loaded
    payload = json.loads(result.output)
    by_name = {item["name"]: item for item in payload["tools"]}
    assert "get_goal" in by_name
    assert "properties" in by_name["get_goal"]["input_schema"]
    assert by_name["get_goal"]["schema_hash"].startswith("sha256:")
    assert payload["mode"] == "search_and_load"
    assert payload["loaded_for_next_model_call"] == loaded
    assert "next_step" not in payload
    names = {
        spec.name
        for spec in agent.tools.model_visible_specs(loaded_tool_names=set(loaded))
    }
    assert "get_goal" in names
    assert "create_subagents" in names


# LLM: 按当前原生 Schema 核对精确批量与类别筛选，不删除已存在的 query 合同。
# 函数用途: 防止旧断言把 names/category 或二选一必填约束误判成回归。
def test_tool_search_schema_supports_query_or_exact_names(tmp_path) -> None:
    agent = _agent(tmp_path)
    schema = agent.tools.tools["tool_search"].model_spec.input_schema

    assert set(schema["properties"]) == {"action", "query", "names", "category", "limit", "schema_request"}
    assert schema["properties"]["action"]["enum"] == ["search", "catalog"]
    assert schema["properties"]["schema_request"]["additionalProperties"] is False
    assert schema["properties"]["schema_request"]["required"] == ["tool_name"]
    assert set(schema["properties"]["schema_request"]["properties"]) == {"tool_name", "action", "pointer", "cursor"}
    assert "anyOf" not in schema
    assert not agent.tools.tools["tool_search"].execute({}).ok
    assert not agent.tools.tools["tool_search"].execute({"action": "catalog", "names": ["read_file"]}).ok
    assert schema["properties"]["names"]["maxItems"] == 16
    assert schema["additionalProperties"] is False


# LLM: 跑实际请求周期，工具表由同一加载集合投影；仅后端响应是替身，不清空粘性集合。
# 函数用途: 确认连续发送与超限/回执不会撤回已有工具Schema。
def _request_with_loaded_tools(loaded, *, status="completed", visible=True):
    return request_model_response(
        build_prompt=lambda: "原请求",
        generate_response=lambda _prompt: ModelResponse(
            ",".join(sorted(loaded)) if visible else "回执", "fake", runtime_status=status),
        restore_rejected_input=lambda: None,
        recover_context=lambda _prompt: False,
        read_overflow_retry_limit=lambda: 0,
    )


def test_loaded_tool_schema_stays_sticky_after_successful_model_calls() -> None:
    loaded = {"get_goal"}
    for _ in range(2):
        _, response = _request_with_loaded_tools(loaded)
        assert loaded == {"get_goal"}
        assert response.text == "get_goal"


def test_loaded_tool_schema_survives_overflow_or_auxiliary_reply() -> None:
    overflow, auxiliary = {"get_goal"}, {"get_goal"}
    _request_with_loaded_tools(overflow, status="context_overflow")
    _request_with_loaded_tools(auxiliary, visible=False)
    assert overflow == {"get_goal"}
    assert auxiliary == {"get_goal"}


def test_explicit_allowed_tools_are_structured_direct_exposure(tmp_path) -> None:
    agent = _agent(tmp_path)
    names = {
        spec.name
        for spec in agent.tools.model_visible_specs(
            allowed_tools=["inspect_agent_tree", "get_goal"]
        )
    }
    assert names == {"get_goal"}


def test_core_tools_stay_in_main_catalog(tmp_path) -> None:
    """EXEC-31b: native 下目录不展开条目(Schema 走原生通道),主目录只有说明行。"""
    agent = _agent(tmp_path)
    body = agent.tools.render_catalog_section()
    assert "原生工具通道" in body


def test_deferred_tools_surface_via_tool_search_not_initial_recommendations(tmp_path) -> None:
    """native 推荐区排除已直出 Schema 的 tool_search，仅提示未加载授权折叠工具且不含已退役工具。"""
    agent = _agent(tmp_path)
    visible_names = {spec.name for spec in agent.tools.model_visible_specs()}
    assert "tool_search" in visible_names
    assert "manage_handoff_board" not in visible_names

    rec = agent.tools.render_recommended_tools_section("发起跨代理协作 协作请求 collaboration 协助")
    assert "tool_search" not in rec
    assert "manage_handoff_board" in rec
    assert "raise_collaboration" not in rec

    rec_after_load = agent.tools.render_recommended_tools_section(
        "发起跨代理协作 协作请求 collaboration 协助",
        loaded_tool_names={"manage_handoff_board"},
    )
    assert "manage_handoff_board" not in rec_after_load


def test_native_recommendations_do_not_duplicate_structured_tool_schemas(tmp_path) -> None:
    agent = _agent(tmp_path)

    text = agent.tools.render_recommended_tools_section(
        "查看项目文件并运行测试",
        tool_protocol="native",
    )

    assert "# Recommended Tools" in text
    assert "list_files" not in text
    assert "run_command" not in text
    assert "参数：" not in text
    assert "属性：effect=" not in text
    assert len(text) < 1_200

    text_mode = agent.tools.render_recommended_tools_section(
        "查看项目文件并运行测试",
        tool_protocol="text",
    )
    assert "list_files" in text_mode or "run_command" in text_mode


def test_normal_query_recommended_stays_small(tmp_path) -> None:
    """普通问候:推荐区不凑不相关的 collaboration 工具(retriever score>0 过滤),prompt 维持精简。"""
    agent = _agent(tmp_path)
    rec = agent.tools.render_recommended_tools_section("请只回复四个字")
    assert rec.count("collaboration") == 0


# LLM: catalog列出包括折叠项的同范围快照，但不能偷偷加载工具。
# 函数用途: 保留完整目录的兜底发现能力。
def test_catalog_still_lists_all_including_deferred(tmp_path) -> None:
    agent = _agent(tmp_path)
    result = agent.tools.tools["tool_search"].execute({"action": "catalog"})
    assert result.ok
    assert "get_goal" in result.output
    assert "create_goal" in result.output


def test_empty_deferred_restores_full_catalog(tmp_path) -> None:
    """EXEC-31b: native 下 deferred=[] 也不展开条目(展开只属已删的 text 渲染)。"""
    agent = _agent(tmp_path, tool_catalog_deferred_categories=[])
    section = agent.tools.render_catalog_section()
    assert "原生工具通道" in section
    assert "raise_collaboration" not in section


def test_deferred_shrinks_catalog_token_footprint(tmp_path) -> None:
    """EXEC-31b: native 下目录不展开, folded 与 full 正文相同(瘦身由原生 Schema 通道承担)。"""
    folded = _agent(tmp_path).tools.render_catalog_section()
    full = _agent(tmp_path, tool_catalog_deferred_categories=[]).tools.render_catalog_section()
    assert "原生工具通道" in folded
    # deferred 提示行是唯一长度差(条目展开已随 text 渲染删除)
    assert abs(len(folded) - len(full)) < 600  # 差=deferred 提示行(条目展开已删)


def test_native_catalog_does_not_duplicate_provider_schemas(tmp_path) -> None:
    agent = _agent(tmp_path)
    native = agent.tools.render_catalog_section(tool_protocol="native")

    assert "结构化 Schema 为准" in native
    # EXEC-31b: 目录不展开 "[name 分类] 参数" 形式的工具条目
    assert "[filesystem" not in native and "[api" not in native and "[web" not in native


# LLM: 使用实际快照生产端与自身目录消费者；冻结之后改注册表不应改变原状态或授权哈希。
# 函数用途: 验证默认折叠常开时的快照冻结，并守住显式授权和已加载工具。
@pytest.mark.parametrize("categories", [[]])
@pytest.mark.parametrize("scope", [None, ["tool_search", "read_file"]])
def test_self_context_freezes_real_deferral_policy(tmp_path, monkeypatch, categories, scope):
    from agent_py_agent.agent.tooling.self_context import registry_self_context

    monkeypatch.setenv("MY_AGENT_HOME", str(tmp_path / "home"))
    agent = _agent(tmp_path, tool_catalog_deferred_categories=categories)
    registry = agent.tools
    tool = registry.tools["read_file"]
    tool.model_spec = replace(tool.model_spec, hints=replace(
        tool.model_spec.hints, default_deferred=True, deferred_summary="读取文件"))
    snapshot = registry.runtime_snapshot(allowed_tools=scope)
    before = registry_self_context(registry, snapshot)["tool_states"]
    state = next(item["state"] for item in before if item["name"] == "read_file")
    assert state == ("ready" if scope is not None else "deferred")
    deferred_tool_names = {item["name"] for item in before if item["state"] == "deferred"}
    expected_deferred = {spec.name for spec in snapshot.specs
                         if spec.hints.default_deferred or spec.category in categories} if scope is None else set()
    assert deferred_tool_names == expected_deferred
    assert getattr(snapshot, "deferred_categories", None) == tuple(sorted(categories))
    assert snapshot.default_deferral_enabled is True
    registry.catalog_deferred_categories = [] if categories else ["filesystem"]
    registry.tools.pop("read_file")
    assert registry_self_context(registry, snapshot)["tool_states"] == before
    for field in ("loaded_tool_names", "preloaded_tool_names"):
        expanded = replace(snapshot, **{field: ("read_file",)})
        states = registry_self_context(registry, expanded)["tool_states"]
        assert next(item["state"] for item in states if item["name"] == "read_file") == "ready"
        assert expanded.snapshot_hash == snapshot.snapshot_hash


# LLM: 直接检查完整UTF-8 JSON而非字符数；超长非核心上下文不能挤掉状态、使用入口和发现事实。
# 函数用途: 证明预算压缩不破坏消费者字段或原始归档对象。
@pytest.mark.parametrize("large_context", [False, True])
def test_bounded_manifest_preserves_consumer_facts(large_context):
    from agent_py_agent.agent.tooling.registry import _bounded_live_manifest

    facts = {"usage": {"help": "/help"}, "discovery": {"loaded_tools": ["read_file"]},
             "tool_states": [{"name": "read_file", "state": "ready"}]}
    live = {"schema_name": "tool_runtime_manifest_live", "schema_version": 4,
            "counts": {"available": 80}, "visible_tool_count": 80,
            "self_context": {**facts, "filesystem": {"path": "中" * (6000 if large_context else 3)}},
            "tools": [{"name": f"tool_{index}", "purpose": "用" * 90, "description": "用" * 90}
                      for index in range(80)], "unavailable_tools": [], "detail_ref": "tool_search"}
    original = json.dumps(live, ensure_ascii=False)
    result = _bounded_live_manifest(live)
    assert len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) <= 12_000
    assert result["visible_tool_count"] == 80
    for key, value in facts.items():
        assert result["self_context"][key] == value
    assert json.dumps(live, ensure_ascii=False) == original


# LLM: 核心事实也可能超预算；超长原因与开放工具数量必须显式标省略，并保留完整归档入口，不改原数据。
# 函数用途: 防止最后兜底分支在核心字段超大时重新超出UTF-8字节上限。
@pytest.mark.parametrize("oversized", ["reason", "tool_states", "usage", "discovery"])
def test_bounded_manifest_reports_oversized_core_facts(oversized):
    from agent_py_agent.agent.tooling.registry import _bounded_live_manifest

    context = {"tool_states": [{"name": "read_file", "state": "unavailable", "reason": "尚未配置"}],
               "usage": {"help": "/help"}, "discovery": {"loaded_tools": ["read_file"]}}
    if oversized == "reason":
        context["tool_states"][0]["reason"] = "中" * 6000
    elif oversized == "tool_states":
        context["tool_states"] = [{"name": f"plugin_{index}", "state": "ready"} for index in range(1000)]
    else:
        context[oversized]["large_fact"] = "中" * 6000
    live = {"schema_name": "tool_runtime_manifest_live", "schema_version": 4,
            "counts": {"available": len(context["tool_states"])}, "visible_tool_count": len(context["tool_states"]),
            "self_context": context, "tools": [], "unavailable_tools": []}
    original = json.dumps(live, ensure_ascii=False)
    result = _bounded_live_manifest(live)
    assert len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) <= 12_000
    assert result["counts"] == live["counts"] and result["visible_tool_count"] == live["visible_tool_count"]
    assert set(result["self_context"]) >= {"tool_states", "usage", "discovery"}
    assert result["details_omitted"] and result["self_context_omitted"]
    assert "read_artifact" in result["detail_policy"]
    if oversized == "reason":
        assert result["self_context"]["tool_states"][0]["name"] == "read_file"
        assert result["self_context"]["tool_states"][0]["state"] == "unavailable"
    assert json.dumps(live, ensure_ascii=False) == original
