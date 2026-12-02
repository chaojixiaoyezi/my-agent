# LLM: #206 经真实 HTTP 入口、原宿主凭据门、Gateway 队列、主运行工具循环与进程内子代理派工验证接入面：只把模型网络换成
#   脚本化假后端；MCP 服务是真实 stdio 子进程（被调用时写标记文件）。断言只读原生工具表、tool_search 回执、拒绝原文、
#   落盘请求与子代理任务记录。共享 owner 部署下管理员与普通用户由原认证中间件按身份头区分角色。
# 模块用途: 回归保护受限 MCP 服务在通用、飞书、终端接入面对管理员与普通用户都不注入、不可搜、不可调用，
#   专用接入面让主代理、子代理、孙代理首轮直出；不可信来源、非法声明或正文自报都不能放宽。
from __future__ import annotations

import http.client
import json
import re
import sys
import threading
import time

import pytest

from agent_py_agent.agent.auth.manager import AuthManager
from agent_py_agent.agent.backends import ModelResponse
from agent_py_agent.agent.backends.base import EchoBackend
from agent_py_agent.agent.common import capacity_profile
from agent_py_agent.agent.conversation import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
)
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.request_worker import _process_gateway_requests
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.tests.support.ci_authenticated_gateway import (
    authenticated_headers,
    authenticated_middleware,
)
from agent_py_agent.tests.test_mcp_client import _ECHO_SERVER

# 宿主请求键按字面量写出：协议名本身就是合同，测试模块也能在旧版本上收集并按行为失败。
REQUEST_SURFACE_KEY = "host_request_surface.v1"
GOAL_SURFACE_KEY = "host_tool_surface.v1"
_RESTRICTED = ("mcp__demo__echo", "mcp__demo__add")
_POLICY = {"allowed_surfaces": ["console"], "eager_surfaces": ["console"]}
# 调用方矩阵：(接入面头, 用户, 通道)；用户 admin 与终端通道 chat 是管理员，其余是普通用户。
_RESTRICTED_CALLERS = {
    "generic-admin": ("", "admin", "http"),
    "generic-user": ("", "user-g", "http"),
    "feishu-admin": ("", "admin", "feishu"),
    "feishu-user": ("", "user-f", "feishu"),
    "tui-admin": ("", "local-agent", "chat"),
    "tui-user": ("", "user-t", "local"),
    "other-surface-user": ("other", "user-o", "http"),
}
_DEDICATED_CALLERS = {
    "dedicated-admin": ("console", "admin", "http"),
    "dedicated-user": ("console", "user-d", "http"),
}
_CHILD, _GRANDCHILD = "surface-child", "surface-grandchild"
# 宿主自起回合里派出的子代理与孙代理（名字互不为子串，按执行上下文里的 agent_name 精确区分）。
_HOST_CHILD, _HOST_GRANDCHILD = "host-child", "host-grandchild"
_AGENT_NAMES = (_HOST_GRANDCHILD, _HOST_CHILD, _GRANDCHILD, _CHILD)
_AGENT_NAME_FIELD = re.compile(r'"agent_name":\s*"([^"]+)"')
_ACTIVE_STATUSES = {"PLANNING", "PENDING", "RUNNING"}
_DONE_RESULT = "[SUBAGENT_RESULT]\n" + json.dumps({
    "status": "DONE", "summary": "已核对工具。", "used_tools": [], "used_skills": [],
    "evidence": [{"kind": "note", "summary": "已核对工具。", "ok": True}], "evidence_packets": [],
    "capability_requests": [], "artifacts": [], "tests": [], "patches": [], "lessons": [], "next_actions": [],
    "blocked_reason": "", "failure_type": ""}, ensure_ascii=False) + "\n[/SUBAGENT_RESULT]"


# 函数用途: 生成被调用时追加标记文件的 echo MCP 服务脚本（标记路径取自 argv[1]）。
def _marked_server_script() -> str:
    lines = _ECHO_SERVER.splitlines()
    index = next(i for i, line in enumerate(lines) if line.strip() == 'elif method == "tools/call":')
    indent = " " * (len(lines[index]) - len(lines[index].lstrip()) + 4)
    lines.insert(index + 1, indent + 'open(sys.argv[1], "a").write("called\\n")')
    return "\n".join(lines) + "\n"


# 函数用途: 从模型请求提示里区分主运行（空串）与本测试创建的子代理、孙代理。
def _agent_key(prompt: str) -> str:
    if "# SubAgent Runner Task" not in prompt:
        return ""
    declared = _AGENT_NAME_FIELD.search(prompt)
    if declared is not None and declared.group(1) in _AGENT_NAMES:
        return declared.group(1)
    return next((name for name in _AGENT_NAMES if name in prompt), "unknown-runner")


# 类用途: 按运行身份回放脚本，并记录每次模型请求看到的原生工具名与消息。
class _ScriptedModel:
    # 函数用途: 初始化按运行身份分组的模型请求记录与回放脚本。
    def __init__(self):
        self.lock = threading.Lock()
        self.calls: dict[str, list[dict[str, object]]] = {}
        self.scripts: dict[str, list[list[dict[str, object]]]] = {}

    # 函数用途: 替换 EchoBackend.generate；子代理脚本用完后交结构化结果，主运行用完后给普通答复。
    def generate(self, backend, prompt, on_chunk=None, tools=None, tool_choice=None, messages=None,
                 on_thinking_delta=None, request_options=None):
        del on_chunk, tool_choice, on_thinking_delta, request_options
        key = _agent_key(prompt)
        with self.lock:
            rows = self.calls.setdefault(key, [])
            index = len(rows)
            rows.append({"tools": [str(item.get("name") or "") for item in tools or []],
                         "messages": json.loads(json.dumps(messages or [], ensure_ascii=False, default=str))})
            script = self.scripts.get(key, [])
            blocks = script[index] if index < len(script) else []
        if blocks:
            return ModelResponse(text="", backend=backend.name, tool_use_blocks=blocks)
        return ModelResponse(text=_DONE_RESULT if key else "已完成。", backend=backend.name)


# 函数用途: 启动挂受限 echo MCP 服务的真实 Gateway HTTP 服务与 Agent，用例结束后停服、收口子代理并关闭 MCP 连接。
@pytest.fixture
def surface_gateway(tmp_path, monkeypatch):
    marker = tmp_path / "mcp-calls.log"
    config = AgentConfig(
        model_backend="echo", enable_tools=True, my_agent_home=str(tmp_path / "home"),
        gateway_native_stream_max=0, tool_vector_search_enabled=False, gateway_per_user_owner_scoping=False,
        mcp_servers={"demo": {"command": sys.executable, "args": ["-c", _marked_server_script(), str(marker)],
                              "connect_timeout": 10, "timeout": 10, **_POLICY}},
    )
    agent = SimpleAgent(config, tmp_path / "workspace")
    agent.backend = EchoBackend()
    agent._subagent_worker_backend_override = EchoBackend()
    model = _ScriptedModel()
    monkeypatch.setattr(EchoBackend, "generate", lambda self, prompt, **kw: model.generate(self, prompt, **kw))
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    middleware = authenticated_middleware(agent.home_paths.root, AuthManager(admin_user_id="admin", auth_enabled=True))
    server = GatewayHTTPServer(0, paths, params=GatewayHTTPServerParams(agent=agent, auth_middleware=middleware))
    # 生产 Gateway 托管作用域：子代理走进程内受管池，与常驻服务一致。
    capacity_profile.reset_gateway_hosted_for_tests()
    hosted = capacity_profile.gateway_hosted_scope()
    hosted.__enter__()
    server.start()
    try:
        yield agent, paths, server.server.server_address[1], model, marker
    finally:
        server.stop()
        _settle_runs(agent, paths)
        hosted.__exit__(None, None, None)
        capacity_profile.reset_gateway_hosted_for_tests()
        agent.tools.close_mcp_clients()


# 函数用途: 以真实 HTTP 请求提交 /ask（或 path 指定的同形入口）；extra_headers 按原样逐条发送（可含重复头）。
def _post_ask(port: int, headers: dict[str, str], body: dict[str, object],
              extra_headers: tuple[tuple[str, str], ...] = (), path: str = "/ask") -> tuple[int, dict]:
    payload = json.dumps(body).encode()
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.putrequest("POST", path)
        for key, value in (("Content-Type", "application/json"), ("Content-Length", str(len(payload))),
                           *headers.items(), *extra_headers):
            connection.putheader(key, value)
        connection.endheaders(payload)
        response = connection.getresponse()
        return response.status, json.loads(response.read() or b"{}")
    finally:
        connection.close()


# 函数用途: 组装调用方的凭据头、身份头与可选接入面头。
def _caller_headers(agent, surface: str, user: str, channel: str) -> dict[str, str]:
    headers = authenticated_headers(agent.home_paths.root, user=user, channel=channel)
    if surface:
        headers["X-Surface"] = surface
    return headers


# 函数用途: 处理已入队请求直到队列为空。
def _drain(agent, paths) -> None:
    for _ in range(20):
        if not _process_gateway_requests(agent, paths, worker_id="s206-surface"):
            return


# 函数用途: 等待本测试派出的子代理全部离开活动状态，避免后台线程跨用例。
def _settle_runs(agent, paths, *, timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        _drain(agent, paths)
        if not any(str(getattr(task.status, "value", task.status)) in _ACTIVE_STATUSES
                   for task in agent.subagents.list_runs()):
            return
        time.sleep(0.1)
    raise AssertionError("子代理没有在限定时间内收口")


# 函数用途: 等待指定运行身份至少发出一次模型请求。
def _wait_for_calls(agent, paths, model: _ScriptedModel, *keys: str, timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        _drain(agent, paths)
        with model.lock:
            if all(model.calls.get(key) for key in keys):
                return
        time.sleep(0.1)
    raise AssertionError(f"缺少模型请求: {[key for key in keys if not model.calls.get(key)]}")


# 函数用途: 从某次模型请求的原生消息里取出指定工具调用的结果正文。
def _tool_result(call: dict[str, object], tool_use_id: str) -> str:
    for message in call["messages"]:
        for block in message.get("content") if isinstance(message.get("content"), list) else ():
            if isinstance(block, dict) and block.get("type") == "tool_result" and block.get("tool_use_id") == tool_use_id:
                content = block.get("content")
                return content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
    raise AssertionError(f"缺少工具结果 {tool_use_id}")


# 函数用途: 解析 tool_search 结果头之后的 JSON 正文。
def _search_payload(text: str) -> dict:
    return json.loads(text.split("\n", 1)[1])


# 函数用途: 生成一次派出单个子代理的原生 create_subagents 调用（同一活动回合内派工去重按目标判定，续跑派工须换目标）。
def _create_child(call_id: str, agent_name: str, tools: list[str],
                  goal: str = "核对当前可用工具后交回结果") -> list[dict[str, object]]:
    return [{"id": call_id, "name": "create_subagents",
             "input": {"items": [{"goal": goal, "agent_name": agent_name, "allowed_tools": tools}]}}]


# 函数用途: 读取本测试派出的子代理记录（按名字）。
def _runs_by_name(agent) -> dict[str, object]:
    return {task.agent_name: task for task in agent.subagents.list_runs()}


# 函数用途: 验证通用、飞书、终端与其它接入面的管理员和普通用户看不到、搜不到、调不动受限 MCP 工具。
@pytest.mark.parametrize("caller", sorted(_RESTRICTED_CALLERS))
def test_restricted_surfaces_never_inject_search_or_execute_mcp_tool(surface_gateway, caller):
    agent, paths, port, model, marker = surface_gateway
    surface, user, channel = _RESTRICTED_CALLERS[caller]
    model.scripts[""] = [
        [{"id": "call-search", "name": "tool_search", "input": {"query": "echo text", "limit": 20}}],
        [{"id": "call-names", "name": "tool_search", "input": {"names": list(_RESTRICTED)}}],
        [{"id": "call-direct", "name": "mcp__demo__echo", "input": {"text": "must not run"}}],
    ]
    status, body = _post_ask(port, _caller_headers(agent, surface, user, channel), {"goal": "列出可用工具"})
    assert status == 202, body
    _drain(agent, paths)

    calls = model.calls[""]
    assert len(calls) >= 4, [call["tools"] for call in calls]
    assert "tool_search" in calls[0]["tools"]
    for call in calls:
        assert not set(_RESTRICTED) & set(call["tools"]), "首轮、搜索后与直呼后都不能注入受限工具"
    by_query = _tool_result(calls[1], "call-search")
    by_name = _search_payload(_tool_result(calls[2], "call-names"))
    assert "mcp__demo" not in by_query, "按能力搜索不能命中受限工具"
    assert "Echo back the provided text" not in by_query and "text to echo" not in by_query
    assert by_name["tools"] == [] and by_name["loaded_for_next_model_call"] == []
    assert sorted(by_name["not_found"]) == sorted(_RESTRICTED), "按名查找只能得到未找到，不能泄露说明或参数"
    # 直呼走原“快照外工具”拒绝路径：本轮零工具执行，且不会给出受限工具的说明。
    refusal = json.dumps(calls[3]["messages"][-1], ensure_ascii=False)
    assert "[tool-protocol-violation]" in refusal and "TOOL_UNAVAILABLE" in refusal, refusal[-800:]
    assert "outside the run snapshot" in refusal and "mcp__demo__echo" in refusal
    assert "Echo back the provided text" not in refusal
    assert not marker.exists(), "受限 MCP 工具绝不能真正执行"


# 函数用途: 验证专用接入面上主代理、子代理、孙代理首轮直出受限 MCP 工具且接入面落盘继承。
@pytest.mark.parametrize("caller", sorted(_DEDICATED_CALLERS))
def test_dedicated_surface_exposes_mcp_tools_on_turn_one_for_main_child_and_grandchild(surface_gateway, caller):
    agent, paths, port, model, marker = surface_gateway
    surface, user, channel = _DEDICATED_CALLERS[caller]
    model.scripts[""] = [_create_child("create-child", _CHILD, [*_RESTRICTED, "create_subagents"])]
    model.scripts[_CHILD] = [_create_child("create-grandchild", _GRANDCHILD, list(_RESTRICTED))]
    status, body = _post_ask(port, _caller_headers(agent, surface, user, channel), {"goal": "派子代理核对工具"})
    assert status == 202, body
    _wait_for_calls(agent, paths, model, "", _CHILD, _GRANDCHILD)
    _settle_runs(agent, paths)

    for key in ("", _CHILD, _GRANDCHILD):
        first = model.calls[key][0]["tools"]
        assert set(_RESTRICTED) <= set(first), (key, first)
    used = [block["name"] for key in ("", _CHILD) for blocks in model.scripts[key] for block in blocks]
    assert "tool_search" not in used, "首轮直出不依赖 tool_search"
    runs = _runs_by_name(agent)
    assert runs[_CHILD].tool_surface == "console" and runs[_GRANDCHILD].tool_surface == "console"
    assert runs[_GRANDCHILD].parent_id == runs[_CHILD].id
    assert not marker.exists(), "首轮可见不等于执行；审批与 effect 门不变"


# 函数用途: 验证受限接入面上父代理无法把隐藏的 MCP 工具授权给子代理。
@pytest.mark.parametrize("caller", ["generic-admin", "feishu-user"])
def test_restricted_surface_children_cannot_be_granted_hidden_mcp_tools(surface_gateway, caller):
    agent, paths, port, model, marker = surface_gateway
    surface, user, channel = _RESTRICTED_CALLERS[caller]
    model.scripts[""] = [_create_child("create-child", _CHILD, [*_RESTRICTED, "create_subagents"])]
    model.scripts[_CHILD] = [
        [{"id": "child-names", "name": "tool_search", "input": {"names": list(_RESTRICTED)}}],
        [{"id": "child-direct", "name": "mcp__demo__echo", "input": {"text": "must not run"}}],
    ]
    status, body = _post_ask(port, _caller_headers(agent, surface, user, channel), {"goal": "派子代理核对工具"})
    assert status == 202, body
    _wait_for_calls(agent, paths, model, "", _CHILD)
    _settle_runs(agent, paths)

    for call in model.calls[_CHILD]:
        assert not set(_RESTRICTED) & set(call["tools"]), call["tools"]
    child = _runs_by_name(agent)[_CHILD]
    assert child.tool_surface == ""
    assert not set(_RESTRICTED) & set(child.allowed_tools), "父快照外的受限工具不能进入子代理授权"
    assert not marker.exists()


# 函数用途: 验证无凭据来源、非法或重复声明、正文自报接入面都不能放宽可见性。
def test_untrusted_or_invalid_surface_declarations_never_widen(surface_gateway):
    agent, paths, port, model, marker = surface_gateway
    inbox = paths.inbox
    # 不可信来源：没有宿主凭据，原凭据门在分发层直接 403，不入队、不进入模型。
    for headers in ({"X-Surface": "console"},
                    {"X-Surface": "console", "X-Gateway-Token": "not-the-credential", "X-User-Id": "user-u",
                     "X-Channel": "http"}):
        status, body = _post_ask(port, headers, {"goal": "列出可用工具"})
        assert status == 403, body
    # 非法或重复声明：统一 400 INVALID_ARGUMENTS，未开始执行。
    trusted = authenticated_headers(agent.home_paths.root, user="user-i", channel="http")
    for value in ("Console", "con sole", "console ", "", "x" * 65, "1console", "-console"):
        status, body = _post_ask(port, {**trusted, "X-Surface": value}, {"goal": "列出可用工具"})
        assert (status, body.get("error_code"), body.get("effect_outcome")) == (400, "INVALID_ARGUMENTS", "not_started"), value
    status, body = _post_ask(port, trusted, {"goal": "列出可用工具"},
                             extra_headers=(("X-Surface", "console"), ("X-Surface", "console")))
    assert (status, body.get("error_code")) == (400, "INVALID_ARGUMENTS")
    assert not list(inbox.glob("*.json")) and not model.calls, "被拒的声明不能入队或进入模型"

    # 正文、metadata 与伪造的宿主键都不是声明通道：请求照常受理，但按通用接入面运行。
    forged = {"goal": "列出可用工具", "surface": "console", REQUEST_SURFACE_KEY: "console",
              "metadata": {"surface": "console", REQUEST_SURFACE_KEY: "console"}}
    status, body = _post_ask(port, trusted, forged)
    assert status == 202, body
    queued, = inbox.glob("*.json")
    assert REQUEST_SURFACE_KEY not in json.loads(queued.read_text(encoding="utf-8"))
    _drain(agent, paths)
    assert model.calls[""] and not set(_RESTRICTED) & set(model.calls[""][0]["tools"])
    assert not marker.exists()


# 函数用途: 验证受信声明在首次受理时冻结进落盘请求（普通与带 message_id 的幂等受理两条路径），worker 按它绑定。
@pytest.mark.parametrize("metadata", [{}, {"message_id": "surface-idempotent-1"}], ids=["plain", "idempotent"])
def test_trusted_surface_is_frozen_into_the_queued_request(surface_gateway, metadata):
    agent, paths, port, model, _marker = surface_gateway
    request = {"goal": "列出可用工具", **({"metadata": metadata} if metadata else {})}
    status, body = _post_ask(port, _caller_headers(agent, "console", "user-d", "http"), request)
    assert status == 202, body
    queued, = paths.inbox.glob("*.json")
    # 首次受理即冻结；恢复或重放读同一落盘记录，worker 按它重新绑定。
    assert json.loads(queued.read_text(encoding="utf-8"))[REQUEST_SURFACE_KEY] == "console"
    if metadata:
        # 同一幂等输入换一个接入面重放：沿首次受理的回执，不改冻结值、不新增排队。
        status, replay = _post_ask(port, _caller_headers(agent, "other", "user-d", "http"), request)
        assert status == 202 and replay.get("request_id") == body.get("request_id"), replay
        assert [path.name for path in paths.inbox.glob("*.json")] == [queued.name]
        assert json.loads(queued.read_text(encoding="utf-8"))[REQUEST_SURFACE_KEY] == "console"
    _drain(agent, paths)
    assert set(_RESTRICTED) <= set(model.calls[""][0]["tools"])


# 函数用途: 按生产 Gateway 循环的组装方式推进真实后台主代理调度器，直到主运行模型请求达到指定次数、指定运行都已
#   发出请求并出现在任务列表里，且派出的运行都已收口（只看任务列表会被延后的索引发布提前放行）。
def _tick_host_turns(agent, paths, model: _ScriptedModel, *, main_calls: int, run_names: tuple[str, ...] = (),
                     timeout: float = 40.0) -> None:
    store = agent.conversation_store
    scheduler = BackgroundMainAgentScheduler({"runtime": BackgroundMainAgentRuntime(agent=agent, store=store),
                                              "store": store})
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        scheduler.tick()
        _drain(agent, paths)
        with model.lock:
            reached = (len(model.calls.get("", [])) >= main_calls
                       and all(model.calls.get(name) for name in run_names))
        runs = agent.subagents.list_runs()
        if (reached and set(run_names) <= {task.agent_name for task in runs}
                and not any(str(getattr(task.status, "value", task.status)) in _ACTIVE_STATUSES for task in runs)):
            return
        time.sleep(0.2)
    raise AssertionError(f"宿主自起回合没有在限定时间内完成：主运行请求 {len(model.calls.get('', []))}/{main_calls}；"
                         f"运行 {[(task.agent_name, str(getattr(task.status, 'value', task.status))) for task in runs]}")


# 函数用途: 启动一轮会派出一个子代理的 /ask，等待子代理回报并收口，返回 /ask 回合结束时的主运行请求数。
def _ask_and_let_child_report(agent, paths, port: int, model: _ScriptedModel, surface: str, host_turn) -> int:
    model.scripts[""] = [_create_child("create-child", _CHILD, [*_RESTRICTED, "create_subagents"]), [], *host_turn]
    status, body = _post_ask(port, _caller_headers(agent, surface, "user-h", "http"), {"goal": "派子代理后继续用工具"})
    assert status == 202, body
    _wait_for_calls(agent, paths, model, "", _CHILD)
    _settle_runs(agent, paths)
    assert len(model.calls[""]) == 2, "子代理回报前 /ask 回合只有两次主运行请求"
    return 2


_HOST_TURN = [
    [{"id": "host-names", "name": "tool_search", "input": {"names": list(_RESTRICTED)}}],
    [{"id": "host-direct", "name": "mcp__demo__echo", "input": {"text": "host turn"}}],
]


# 函数用途: 验证专用接入面会话里子代理回报后宿主自起的回合沿用子代理记录的接入面：每次请求都直出受限工具、
#   tool_search 能找到、直呼真正执行；该回合再派的子代理与孙代理同样继承并首轮可见。
def test_host_started_turn_after_child_reports_keeps_the_dedicated_surface(surface_gateway):
    agent, paths, port, model, marker = surface_gateway
    host_turn = [*_HOST_TURN, _create_child("create-host-child", _HOST_CHILD, [*_RESTRICTED, "create_subagents"],
                                            goal="回报后继续用受限工具核对结果")]
    model.scripts[_HOST_CHILD] = [_create_child("create-host-grandchild", _HOST_GRANDCHILD, list(_RESTRICTED),
                                                goal="由续跑派出的子代理再委派核对")]
    before = _ask_and_let_child_report(agent, paths, port, model, "console", host_turn)
    assert _runs_by_name(agent)[_CHILD].tool_surface == "console"
    _tick_host_turns(agent, paths, model, main_calls=before + 4, run_names=(_HOST_CHILD, _HOST_GRANDCHILD))

    host_calls = model.calls[""][before:before + 4]
    for call in host_calls:
        assert set(_RESTRICTED) <= set(call["tools"]), call["tools"]
    found = _search_payload(_tool_result(host_calls[1], "host-names"))
    assert found["not_found"] == [] and sorted(tool["name"] for tool in found["tools"]) == sorted(_RESTRICTED)
    assert "TOOL_UNAVAILABLE" not in json.dumps(host_calls[2]["messages"][-1], ensure_ascii=False)
    assert marker.exists(), "宿主自起回合里的直呼必须真正执行到 MCP 服务"
    runs = _runs_by_name(agent)
    assert {_HOST_CHILD, _HOST_GRANDCHILD} <= set(runs), _tool_result(host_calls[3], "create-host-child")[:1200]
    assert runs[_HOST_CHILD].tool_surface == "console" and runs[_HOST_GRANDCHILD].tool_surface == "console"
    assert runs[_HOST_GRANDCHILD].parent_id == runs[_HOST_CHILD].id
    for key in (_HOST_CHILD, _HOST_GRANDCHILD):
        assert set(_RESTRICTED) <= set(model.calls[key][0]["tools"]), (key, model.calls[key][0]["tools"])


# 函数用途: 对照组：通用接入面会话里子代理回报后宿主自起的回合仍是通用接入面，受限工具不注入、搜不到、直呼被拒且不执行。
def test_host_started_turn_of_a_generic_conversation_stays_generic(surface_gateway):
    agent, paths, port, model, marker = surface_gateway
    before = _ask_and_let_child_report(agent, paths, port, model, "", list(_HOST_TURN))
    assert _runs_by_name(agent)[_CHILD].tool_surface == ""
    _tick_host_turns(agent, paths, model, main_calls=before + 3)

    host_calls = model.calls[""][before:before + 3]
    for call in host_calls:
        assert not set(_RESTRICTED) & set(call["tools"]), call["tools"]
    found = _search_payload(_tool_result(host_calls[1], "host-names"))
    assert found["tools"] == [] and sorted(found["not_found"]) == sorted(_RESTRICTED)
    refusal = json.dumps(host_calls[2]["messages"][-1], ensure_ascii=False)
    assert "TOOL_UNAVAILABLE" in refusal and "outside the run snapshot" in refusal, refusal[-600:]
    assert not marker.exists()


# 函数用途: 验证 Gateway 重启后（新 Agent 实例、新 MCP 连接、新上下文）宿主自起回合仍按子代理落盘记录绑定接入面。
def test_restarted_gateway_host_turn_binds_the_child_recorded_surface(surface_gateway, tmp_path):
    agent, paths, port, model, marker = surface_gateway
    before = _ask_and_let_child_report(agent, paths, port, model, "console", list(_HOST_TURN))
    restarted = SimpleAgent(agent.config, tmp_path / "workspace")
    restarted.backend = EchoBackend()
    restarted._subagent_worker_backend_override = EchoBackend()
    try:
        _tick_host_turns(restarted, gateway_paths(restarted), model, main_calls=before + 3)
        host_calls = model.calls[""][before:before + 3]
        for call in host_calls:
            assert set(_RESTRICTED) <= set(call["tools"]), call["tools"]
        found = _search_payload(_tool_result(host_calls[1], "host-names"))
        assert found["not_found"] == [] and sorted(tool["name"] for tool in found["tools"]) == sorted(_RESTRICTED)
        assert marker.exists()
    finally:
        restarted.tools.close_mcp_clients()


_GOAL_CONTINUATION = [
    [{"id": "goal-names", "name": "tool_search", "input": {"names": list(_RESTRICTED)}}],
    [{"id": "goal-direct", "name": "mcp__demo__echo", "input": {"text": "goal continuation"}}],
    [{"id": "goal-done", "name": "update_goal", "input": {"status": "complete"}}],
]


# 函数用途: 启动一轮只创建持续目标的 /ask，等它收口，返回该回合的主运行请求数与新建的目标记录。
def _ask_and_create_goal(agent, paths, port: int, model: _ScriptedModel, surface: str):
    model.scripts[""] = [[{"id": "goal-create", "name": "create_goal", "input": {"objective": "持续用可用工具核对结果"}}],
                         [], *_GOAL_CONTINUATION]
    status, body = _post_ask(port, _caller_headers(agent, surface, "user-g", "http"), {"goal": "给自己设一个持续目标"})
    assert status == 202, body
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        _drain(agent, paths)
        with model.lock:
            answered = len(model.calls.get("", [])) >= 2
        if answered and not list(paths.inbox.glob("*.json")):
            break
        time.sleep(0.1)
    assert len(model.calls[""]) == 2, "持续目标的 /ask 回合只有两次主运行请求"
    store = agent.conversation_store
    goals = [goal for thread in store.threads.list(limit=10) for goal in store.goals.list(thread.thread_id)]
    assert [goal.status for goal in goals] == ["active"], goals
    return 2, goals[0]


# 函数用途: 断言持续目标续跑的每次请求都直出受限工具、按名搜索全部找到、直呼没有被拒且真正执行到 MCP 服务。
def _assert_continuation_has_restricted_tools(calls: list[dict[str, object]], marker) -> None:
    assert len(calls) == 4, len(calls)
    for call in calls:
        assert set(_RESTRICTED) <= set(call["tools"]), call["tools"]
    found = _search_payload(_tool_result(calls[1], "goal-names"))
    assert found["not_found"] == [] and sorted(tool["name"] for tool in found["tools"]) == sorted(_RESTRICTED)
    assert "TOOL_UNAVAILABLE" not in json.dumps(calls[2]["messages"][-1], ensure_ascii=False)
    assert marker.exists(), "持续目标续跑里的直呼必须真正执行到 MCP 服务"


# 函数用途: 断言持续目标续跑是通用接入面：受限工具不注入、按名搜不到、直呼被快照外拒绝且没有执行。
def _assert_continuation_is_generic(calls: list[dict[str, object]], marker) -> None:
    assert len(calls) == 4, len(calls)
    for call in calls:
        assert not set(_RESTRICTED) & set(call["tools"]), call["tools"]
    found = _search_payload(_tool_result(calls[1], "goal-names"))
    assert found["tools"] == [] and sorted(found["not_found"]) == sorted(_RESTRICTED)
    refusal = json.dumps(calls[2]["messages"][-1], ensure_ascii=False)
    assert "TOOL_UNAVAILABLE" in refusal and "outside the run snapshot" in refusal, refusal[-600:]
    assert not marker.exists()


# 函数用途: 验证专用接入面回合创建的持续目标把冻结接入面落在目标记录上，宿主续跑该目标时沿用它。
def test_goal_continuation_of_a_dedicated_turn_keeps_the_surface(surface_gateway):
    agent, paths, port, model, marker = surface_gateway
    before, goal = _ask_and_create_goal(agent, paths, port, model, "console")
    _tick_host_turns(agent, paths, model, main_calls=before + 4)
    _assert_continuation_has_restricted_tools(model.calls[""][before:before + 4], marker)
    assert goal.metadata.get(GOAL_SURFACE_KEY) == "console", goal.metadata


# 函数用途: 对照组：通用接入面回合创建的持续目标不写接入面键，续跑仍是通用接入面：受限工具不注入、搜不到、直呼被拒且不执行。
def test_goal_continuation_of_a_generic_turn_stays_generic(surface_gateway):
    agent, paths, port, model, marker = surface_gateway
    before, goal = _ask_and_create_goal(agent, paths, port, model, "")
    assert GOAL_SURFACE_KEY not in goal.metadata, goal.metadata
    _tick_host_turns(agent, paths, model, main_calls=before + 4)
    _assert_continuation_is_generic(model.calls[""][before:before + 4], marker)


# 函数用途: 验证 Gateway 重启后（新 Agent 实例、新 MCP 连接、新上下文）持续目标续跑仍按目标记录上冻结的接入面绑定。
def test_restarted_gateway_goal_continuation_keeps_the_surface(surface_gateway, tmp_path):
    agent, paths, port, model, marker = surface_gateway
    before, _goal = _ask_and_create_goal(agent, paths, port, model, "console")
    restarted = SimpleAgent(agent.config, tmp_path / "workspace")
    restarted.backend = EchoBackend()
    restarted._subagent_worker_backend_override = EchoBackend()
    try:
        _tick_host_turns(restarted, gateway_paths(restarted), model, main_calls=before + 4)
        _assert_continuation_has_restricted_tools(model.calls[""][before:before + 4], marker)
    finally:
        restarted.tools.close_mcp_clients()


_GOAL_COMMAND = "/goal 持续用可用工具核对结果"


# 函数用途: 以 /goal 会话命令（宿主直接处理、不调用模型）建立持续目标，返回新目标记录；续跑脚本从主运行第一次请求开始。
def _create_goal_by_command(agent, paths, port: int, model: _ScriptedModel, *, route: str, surface: str):
    model.scripts[""] = list(_GOAL_CONTINUATION)
    body: dict[str, object] = {"metadata": {"message_id": f"goal-command-{route.strip('/')}-{surface or 'generic'}"}}
    body["goal" if route == "/ask" else "command"] = _GOAL_COMMAND
    status, answer = _post_ask(port, _caller_headers(agent, surface, "user-j", "http"), body, path=route)
    assert status in (200, 202), answer
    store = agent.conversation_store
    goals: list[object] = []
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and not goals:
        _drain(agent, paths)
        goals = [goal for thread in store.threads.list(limit=10) for goal in store.goals.list(thread.thread_id)]
        time.sleep(0.1)
    assert [goal.status for goal in goals] == ["active"], (answer, goals)
    assert not model.calls.get(""), "/goal 命令由宿主处理，不调用模型"
    return goals[0]


# 函数用途: 验证经专用接入面 /ask 送达的 /goal 命令把本次 /ask 已绑定的接入面冻结到目标记录上，宿主续跑沿用它。
def test_goal_command_over_a_dedicated_ask_keeps_the_surface(surface_gateway):
    agent, paths, port, model, marker = surface_gateway
    goal = _create_goal_by_command(agent, paths, port, model, route="/ask", surface="console")
    _tick_host_turns(agent, paths, model, main_calls=4)
    _assert_continuation_has_restricted_tools(model.calls[""][:4], marker)
    assert goal.metadata.get(GOAL_SURFACE_KEY) == "console", goal.metadata


# 函数用途: 对照组：不带 X-Surface 的 /ask，以及不接受接入面声明的 /control（即使带了 X-Surface 头）送达的 /goal 命令，
#   目标记录都不写接入面键，续跑按通用接入面。
@pytest.mark.parametrize(("route", "surface"), [("/ask", ""), ("/control", "console")], ids=["ask-generic", "control"])
def test_goal_command_without_a_declared_surface_stays_generic(surface_gateway, route, surface):
    agent, paths, port, model, marker = surface_gateway
    goal = _create_goal_by_command(agent, paths, port, model, route=route, surface=surface)
    assert GOAL_SURFACE_KEY not in goal.metadata, goal.metadata
    _tick_host_turns(agent, paths, model, main_calls=4)
    _assert_continuation_is_generic(model.calls[""][:4], marker)
