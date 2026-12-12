"""在两种身份的真实注册表上检查搜索、拒绝指引和可见定义。"""
import itertools
import json

import pytest

from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts.business_api import register_business_tools
from agent_py_agent.agent.gateway_parts.business_host_ports import wire_business_host_ports
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.tooling.tool_aliases import RENAMED_TOOLS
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


def test_memory_verbs_load_writable_tool_without_model_settings(call):
    for query in ("记忆", "长期记忆", "记住", "事实", "记下来", "忘掉", "memory",
                  *(verb + "记忆" for verb in ["保存", "写入", "添加", "修改", "删除", "更新", "列出"]),
                  *(verb + " memory" for verb in ["save", "write", "add", "edit", "modify", "delete", "update", "list", "remove"])):
        names = _search(call, query=query)["loaded_for_next_model_call"]
        assert "remember" in names and "manage_models" not in names, (query, names)
    assert "manage_models" in _search(call, query="语义记忆")["loaded_for_next_model_call"]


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
