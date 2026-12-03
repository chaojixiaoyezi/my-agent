# LLM: #208 决策 3 升级兼容回归（Astra-1 W2-B-10）：旧版（dfbfb0537）缓存钉住期的发现只写发现史与版本、不写待并入键。
#   从未提交过 Compact 的线程（代次 0）里，这类发现在首个新 Compact 边界按待并入进入原生工具菜单；同版本写入作对照；
#   代次 ≥1 的旧状态无法区分待并入与此前 Compact 的有意移出，不重新引入，重新搜索后再按待并入进入。
#   真实 ToolRegistry（本地 stdio MCP 回显服务按延迟类别登记）、真实 tool_search、Store、checkpoint 与 CAS；
#   提供商协议证据和摘要响应使用本地夹具，不发真实模型请求。
# 模块用途: 钉住旧写入方 → 新读取方、同版本对照与代次 ≥1 不重引入时交给模型的原生工具菜单。
from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.native_tool_protocol import native_tool_presentation_scope
from agent_py_agent.agent.conversation.compact import (
    ConversationCompactOptions,
    prepare_conversation_context,
)
from agent_py_agent.agent.conversation.tool_discovery import (
    PENDING_DISCOVERED_TOOLS_KEY,
    persist_discovered_tools,
)
from agent_py_agent.agent.tooling.registry import (
    ToolRegistry,
    ToolRegistryParams,
    _search_deferred_tool_result,
)
from agent_py_agent.tests.test_cache_r2_tool_discovery_pin import _verified_params
from agent_py_agent.tests.test_gateway_conversation_compact import (
    _agent,
    _context,
    _request,
    _SummaryBackend,
)
from agent_py_agent.tests.test_mcp_registration import _echo_servers_config

_KEY = "mcp__demo__echo"


# 函数用途: 建真实代理（缓存钉住开启）、真实工具注册表（MCP 工具按延迟类别登记）与一个新线程；结束时关闭 MCP 客户端。
@pytest.fixture
def pinned_case(tmp_path, monkeypatch):
    agent = _agent(tmp_path, context_tokens=500_000)
    agent.config.tool_discovery_cache_pin_enabled = True
    agent.backend = _SummaryBackend()
    registry = ToolRegistry(ToolRegistryParams(
        workspace_root=tmp_path, max_chars=6000, max_entries=100, max_matches=30, web_max_chars=12000,
        http_timeout=30, catalog_limit=20, retrieval_limit=3, vector_search_enabled=False,
        catalog_deferred_categories=["mcp"], mcp_servers=_echo_servers_config(), defer_mcp_connect=False,
        live_config=agent.config,
    ))
    agent.tools = registry
    thread_id = _context(agent, _request("ou_s208_upgrade"), "seed", "start").thread_id
    try:
        yield SimpleNamespace(
            agent=agent, registry=registry, store=agent.conversation_store, thread_id=thread_id,
            monkeypatch=monkeypatch,
        )
    finally:
        registry.close_mcp_clients()


# 函数用途: 真实 tool_search 找到延迟的 MCP 工具，并按当前写入方把结果信封记入线程（钉住期只记发现，不进原生表）。
def _search_and_record(case):
    # 搜索使用可脱表调用的协议证据，摘要继续使用独立的假后端。
    with case.monkeypatch.context() as patch:
        params = _verified_params(case.agent, patch, task_attributes={"conversation_thread_id": case.thread_id})
        with native_tool_presentation_scope(case.agent, params):
            outcome = _search_deferred_tool_result(
                case.registry, _KEY, limit=3, snapshot=params.tool_runtime_snapshot,
            )
    envelope = outcome.result_envelope
    live = json.loads(envelope["tool_output_policy"]["live_prompt_output"])
    assert _KEY in live["callable_by_name"]
    assert live["loaded_for_next_model_call"] == []
    assert envelope["tool_search"]["schema_delivery"] == "inline"
    persist_discovered_tools(case.agent, params, {"tool": "tool_search", "tool_result_envelope": envelope})
    current = case.store.threads.require(case.thread_id)
    assert _KEY not in current.loaded_tool_names and _KEY in current.metadata["discovered_tool_history"]
    return current


# 函数用途: 把当前写入结果改写成旧版 canonical 形状：旧写入方与新写入方只差待并入键（旧版只写发现史与版本）。
def _as_old_release_state(case):
    def strip(thread):
        metadata = {key: value for key, value in thread.metadata.items() if key != PENDING_DISCOVERED_TOOLS_KEY}
        return replace(thread, metadata=metadata)

    old = case.store.threads.update_atomic(case.thread_id, strip)
    assert PENDING_DISCOVERED_TOOLS_KEY not in old.metadata
    assert old.metadata["discovered_tool_revisions"][_KEY] >= 1
    return old


# 函数用途: 追加一段足以压缩的历史并执行一次真实 Compact，返回提交后线程与交给模型的原生工具菜单名字。
def _compact_and_menu(case, turn):
    for role in ("user", "assistant"):
        case.store.messages.append({"thread_id": case.thread_id, "role": role,
                                    "content": f"{turn} " + "history sample " * 4_800})
    result = prepare_conversation_context(case.agent, case.store, case.store.threads.require(case.thread_id),
                                          options=ConversationCompactOptions(force=True))
    assert result.compacted
    thread = case.store.threads.require(case.thread_id)
    menu = case.registry.model_visible_specs(loaded_tool_names=thread.loaded_tool_names,
                                             runtime_snapshot=case.registry.runtime_snapshot())
    return thread, tuple(spec.name for spec in menu)


# 函数用途: 旧写入方 → 新读取方：代次 0 的旧版钉住期发现在首个新 Compact 边界进入原生菜单，第二代仍在；翻译只发生一次。
def test_old_release_pinned_discovery_reaches_native_menu_at_first_new_compact(pinned_case):
    case = pinned_case
    _search_and_record(case)
    old = _as_old_release_state(case)
    assert old.compact_generation == 0 and old.loaded_tool_names == ()
    revisions = dict(old.metadata["discovered_tool_revisions"])
    for generation in (1, 2):
        thread, menu = _compact_and_menu(case, generation)
        assert thread.compact_generation == generation
        assert _KEY in menu and thread.loaded_tool_names == (_KEY,)
        assert not thread.metadata.get(PENDING_DISCOVERED_TOOLS_KEY)
        assert thread.metadata["discovered_tool_revisions"] == revisions


# 函数用途: 同版本对照：新写入方记下待并入键，新读取方在首个 Compact 边界把它放进原生菜单，并清空待并入键。
def test_same_release_pinned_discovery_reaches_native_menu(pinned_case):
    case = pinned_case
    recorded = _search_and_record(case)
    assert recorded.metadata[PENDING_DISCOVERED_TOOLS_KEY] == [_KEY]
    thread, menu = _compact_and_menu(case, 1)
    assert _KEY in menu and thread.loaded_tool_names == (_KEY,)
    assert thread.metadata[PENDING_DISCOVERED_TOOLS_KEY] == []


# 函数用途: 代次 ≥1 的旧状态（此前 Compact 已移出、无待并入键）不在后续 Compact 重新引入；重新搜索后再按待并入进入菜单。
def test_removal_by_an_earlier_compact_is_not_reintroduced_without_a_new_search(pinned_case):
    case = pinned_case
    _search_and_record(case)
    _as_old_release_state(case)
    first, menu = _compact_and_menu(case, 1)
    assert _KEY in menu
    removed = case.store.threads.update_atomic(case.thread_id, lambda thread: replace(thread, loaded_tool_names=()))
    assert removed.compact_generation == 1 and _KEY in removed.metadata["discovered_tool_history"]
    second, menu = _compact_and_menu(case, 2)
    assert _KEY not in menu and second.loaded_tool_names == ()
    _search_and_record(case)
    third, menu = _compact_and_menu(case, 3)
    assert _KEY in menu and third.loaded_tool_names == (_KEY,)
