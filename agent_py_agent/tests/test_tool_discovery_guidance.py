"""在两种身份的真实注册表上检查搜索、拒绝指引和可见定义。"""
import itertools
import json

import pytest

from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts.business_api import register_business_tools
from agent_py_agent.agent.gateway_parts.business_host_ports import wire_business_host_ports
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.tooling.tool_aliases import RENAMED_TOOLS
from agent_py_agent.agent.user_space.feishu_cloud_authorization import (
    CLOUD_OPERATIONS,
    USER_ONLY_ACTIONS,
)
from agent_py_agent.agent.user_space.resource_grants import resource_operation_allowed
from agent_py_agent.tests._tool_runtime_harness import execute_registry_test_call


@pytest.fixture(scope="module", params=["local", "feishu"])
def agent(request, tmp_path_factory):
    root = tmp_path_factory.mktemp("discovery")
    owner = {} if request.param == "local" else {
        "my_agent_owner_provider": "feishu", "my_agent_owner_kind": "user", "my_agent_owner_id": "ou_discovery",
    }
    host = SimpleAgent(AgentConfig(model_backend="echo", my_agent_home=str(root / "home"), enable_plugins=False,
                                   execution_mode="local_unmanaged", **owner), root / "work")
    wire_business_host_ports(host)
    register_business_tools(host)
    return host


@pytest.fixture
def call(agent, request):
    ids = itertools.count()

    def invoke(name, **params):
        return execute_registry_test_call(agent.tools, name, params, register_with=agent,
                                          call_id=f"{request.function.__name__}-{next(ids)}")

    return invoke


def _search(call, **params):
    result = call("tool_search", **params)
    assert result.ok, result.error_code
    return json.loads(result.output)


def test_purpose_terms_load_only_matching_tools(call):
    broad = _search(call, query="执行")
    assert not broad["loaded_for_next_model_call"]
    assert "business_execution" in {row["name"] for row in broad["candidates"]}
    for query, expected in (("查询", []), ("配置", ["user_config"]), ("找人", ["channel_messages"]),
                            ("怎么找人", ["channel_messages"]), ("搜消息", ["channel_messages"]),
                            ("脚本", ["scripts"]), ("后台代理", ["business_execution"])):
        assert _search(call, query=query)["loaded_for_next_model_call"] == expected, query
    assert not _search(call, query="找人", category="system")["loaded_for_next_model_call"]


@pytest.mark.parametrize(("query", "expected"), [
    ("查消息", "channel_messages"),
    ("列出会话", "channel_messages"),
    ("恢复技能", "skill_feedback"),
])
def test_compound_purpose_avoids_unrelated_tools(call, query, expected):
    assert _search(call, query=query)["loaded_for_next_model_call"] == [expected]


def test_memory_verbs_load_writable_tool_without_model_settings(call):
    for query in ("记忆", "长期记忆", "记住", "事实", "记下来", "忘掉", "memory",
                  *(verb + "记忆" for verb in ["保存", "写入", "添加", "修改", "删除", "更新", "列出"]),
                  *(verb + " memory" for verb in ["save", "write", "add", "edit", "modify", "delete", "update", "list", "remove"])):
        names = _search(call, query=query)["loaded_for_next_model_call"]
        assert "remember" in names and "manage_models" not in names, (query, names)
    assert "manage_models" in _search(call, query="语义记忆")["loaded_for_next_model_call"]


@pytest.mark.parametrize(("name", "guidance"), [
    ("search_text", ("files_with_matches", "完整编号", "只回所问字段")),
    ("find_files", ("完整查完仍无匹配", "不用再列目录")),
    ("create_subagents", ("独立读取", "路径和问题", "勿先读写")),
    ("get_goal", ("省略 target_run_id", "不用列子代理")),
    ("manage_models", ("profiles", "available=true", "按 model_name 去重")),
    ("remember", ("明确要记住", "用 add 提交", "预览确认")),
    ("memory_search", ("项目名", "命中就回答", "无需翻目录或重存记忆")),
    ("channel_messages", ("status 只查读取权限", "当前会话已知的飞书发送能力",
                          "无需查看其他会话或远端节点", "勿试发")),
    ("task_progress", ("当前会话的待办", "没有未完成项就回答", "不用查目标或监控")),
    ("request_credentials", ("只有别名先用 list 看本空间账本", "匹配后用 status 核实可用性",
                             "未获授权也不能判定不存在", "不发卡、不申请、不展示账号内容")),
])
def test_tool_guidance_matches_read_and_write_boundaries(agent, name, guidance):
    spec = agent.tools.tools[name].model_spec
    for instruction in guidance:
        assert instruction in spec.description


def test_admin_persona_refusal_redirects_only_to_read_only_lookup(agent):
    from agent_py_agent.agent.tooling.admin_controls_tool import AdminControlsTool

    outcome = AdminControlsTool(agent).execute({"action": "get_user_persona", "target_owner_id": "local/main"})
    assert not outcome.ok
    assert outcome.effect_outcome == "not_started"
    assert "查询当前助手请停止管理查询" in outcome.next_action
    assert 'update_persona(action="list", target="soul")' in outcome.next_action


def test_redirect_avoids_sibling_parameters(call, monkeypatch):
    for name, action, extra in (
        ("skill_transfer", "status", {"target": {"provider": "local", "owner_kind": "user", "owner_id": "demo"}}),
        ("channel_messages", "search", {"selector": "user", "query": "示例", "chat_types": ["group"]}),
        ("user_config", "decision_read", {"changes": {"enabled": True}}),
    ):
        old = "legacy_" + name
        monkeypatch.setitem(RENAMED_TOOLS, old, (name, action))
        rejected = call(name, action=action, **extra)
        assert not rejected.ok and rejected.effect_outcome == "not_started", name
        redirect = call(old)
        assert not redirect.ok and not redirect.handler_executed
        guidance = redirect.metadata["next_action"]
        forbidden = next(reversed(extra))
        assert f"action={action}" in guidance and forbidden not in guidance
        assert forbidden not in redirect.metadata["error_details"]["allowed_parameters"]


def test_renamed_query_resolves_exact_token_only(call, monkeypatch):
    old = "legacy_skill_status"
    monkeypatch.setitem(RENAMED_TOOLS, old, ("skill_transfer", "status"))
    receipt = _search(call, query=f"{old} 查看状态")
    assert receipt["loaded_for_next_model_call"] == ["skill_transfer"]
    assert receipt["renamed_aliases"][0]["action"] == "status"
    assert "renamed_aliases" not in _search(call, query=f"other_{old} 查看状态")


def test_cloud_grants_match_runtime_operations(agent, call, tmp_path):
    if agent.home_paths.owner_provider == "feishu":
        assert not _search(call, names=["admin_controls"])["tools"]
        denied = call("admin_controls", action="resources", owner_id=agent.home_paths.owner_id)
        assert not denied.ok and not denied.handler_executed
        admin = SimpleAgent(AgentConfig(model_backend="echo", my_agent_home=str(agent.home_paths.root),
                                        execution_mode="local_unmanaged", enable_plugins=False), tmp_path)
        target = agent
    else:
        admin = agent
        target = SimpleAgent(AgentConfig(model_backend="echo", my_agent_home=str(agent.home_paths.root),
                                         execution_mode="local_unmanaged", enable_plugins=False,
                                         my_agent_owner_kind="user", my_agent_owner_id="recipient"), tmp_path)
    home = target.home_paths
    ids = itertools.count()

    def grant(name, **params):
        return execute_registry_test_call(admin.tools, name, params, register_with=admin,
                                          call_id=f"grant-{next(ids)}")

    schema = _search(grant, names=["admin_controls"])["tools"][0]["input_schema"]
    description = schema["properties"]["resource"]["properties"]["operations"]["description"]
    for kind, typo in (("sheet", "sheet_write"), ("docx", "docx_read"), ("wiki", "document_read")):
        operations = [op.action for op in CLOUD_OPERATIONS.values()
                      if op.resource_type == kind and op.action not in USER_ONLY_ACTIONS]
        resource = dict(provider="feishu", resource_type=kind, resource_token="demo", operations=operations)
        ok = grant("admin_controls", action="grant_resource", owner_id=home.owner_id, resource=resource)
        assert ok.ok, ok.output
        bad = grant("admin_controls", action="grant_resource", owner_id=home.owner_id,
                    resource={**resource, "operations": [typo]})
        assert not bad.ok and bad.effect_outcome == "not_started"
        for operation in operations:
            assert operation in description and operation in bad.output
            assert resource_operation_allowed(home, "feishu", kind, "demo", operation)
        assert not resource_operation_allowed(home, "feishu", kind, "demo", typo)


def test_transfer_explains_local_main(call):
    target = {"provider": "local", "owner_kind": "user", "owner_id": "main"}
    result = call("skill_transfer", action="prepare", target=target,
                  skills=[{"stable_id": "owner:demo", "content_sha256": "a" * 64}])
    assert result.error_code == "SKILL_TRANSFER_OWNER_INVALID" and result.effect_outcome == "not_started"
    for field in ('provider="local"', 'owner_kind="main"', 'owner_id="main"'):
        assert field in result.output
    schema = _search(call, names=["skill_transfer"])["tools"][0]["input_schema"]
    assert "main" in schema["properties"]["target"]["properties"]["owner_kind"]["description"]


def test_package_read_needs_explicit_get(call):
    invalid = call("skill_search", package_id="demo-pack", resource_path="methods/a.md")
    assert invalid.error_code == "TOOL_INVALID_ARGUMENTS" and "action=get" in invalid.output
    schema = _search(call, names=["skill_search"])["tools"][0]["input_schema"]
    hint = schema["properties"]["action"]["description"]
    assert "能力包" in hint and 'action="get"' in hint


def test_discovery_description_names_deferred_domains(call):
    description = _search(call, names=["tool_search"])["tools"][0]["description"]
    for domain in ("脚本", "监控", "记忆", "技能", "网页", "飞书", "消息", "模型", "配置", "数据源", "人格"):
        assert domain in description


def test_web_summaries_reach_visible_catalog(agent, call):
    section = agent.tools.render_catalog_section()
    for name in ("web_fetch", "web_search"):
        summary = agent.tools.tools[name].model_spec.hints.deferred_summary
        assert summary and f"{name}：{summary}" in section
        assert _search(call, query=name)["loaded_for_next_model_call"] == [name]
