# LLM: #206 配置、注册表快照与子代理传递的合同测试：MCP 服务是真实 stdio 子进程，子代理经真实创建入口落盘、经真实运行起点
#   （write_execution_context）补绑；不替换权限门。断言只读快照、目录文本、搜索回执与 canonical 任务记录。
# 模块用途: 回归保护接入面策略的严格配置校验、缺省配置逐字节不变、隐藏与首轮直出、模型无法自设接入面、
#   子孙继承不可改换、恢复或重启后的子代理保持接入面，以及同线程内联孙代理不改写父运行的解析。
from __future__ import annotations

import contextvars
import json
import sys
from dataclasses import asdict

import pytest

from agent_py_agent.agent.agent_core.orchestration.create_policy import create_task_attributes
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.subagents.capability_scope import (
    DIRECT_PARENT_TOOL_AUTHORITY_ATTR,
    bind_creation_tool_authority,
)
from agent_py_agent.agent.subagents.services.base import CreateRunParams
from agent_py_agent.agent.subagents.services.persistence.service import task_from_payload
from agent_py_agent.agent.tooling.mcp_client import MCPError, MCPServerConfig
from agent_py_agent.agent.tooling.mcp_registration import parse_mcp_servers
from agent_py_agent.agent.tooling.mcp_surface import (
    bound_run_tool_surface,
    note_child_run_tool_surface,
    resolve_run_tool_surface,
)
from agent_py_agent.agent.tooling.models import ToolInvocationContext
from agent_py_agent.agent.tooling.registry import ToolRegistry, ToolRegistryParams, ToolSearchTool
from agent_py_agent.tests.test_mcp_registration import _echo_servers_config

_RESTRICTED = ("mcp__demo__add", "mcp__demo__echo")
_POLICY = {"allowed_surfaces": ["console"], "eager_surfaces": ["console"]}


# 函数用途: 构造挂真实 echo MCP 服务的注册表；mcp 类别按默认渐进披露折叠。
def _registry(tmp_path, policy: dict[str, object]) -> ToolRegistry:
    config = _echo_servers_config()
    config["demo"].update(policy)
    return ToolRegistry(ToolRegistryParams(
        workspace_root=tmp_path, max_chars=6000, max_entries=100, max_matches=30, web_max_chars=12000,
        http_timeout=30, catalog_limit=20, retrieval_limit=3, vector_search_enabled=False,
        catalog_deferred_categories=["mcp"], mcp_servers=config, defer_mcp_connect=False,
    ))


# 函数用途: 收集一个快照对模型可见的全部输出：原生工具表、目录文本、能力搜索与按名搜索回执。
def _model_surface_output(registry: ToolRegistry, snapshot) -> dict[str, object]:
    search = ToolSearchTool(registry)
    context = ToolInvocationContext(runtime_snapshot=snapshot)
    return {
        "native": [spec.name for spec in registry.model_visible_specs(runtime_snapshot=snapshot)],
        "catalog": registry.render_catalog_section(runtime_snapshot=snapshot),
        "search": [spec.name for spec in registry.search_deferred_specs("echo text", runtime_snapshot=snapshot)],
        "by_name": search.execute_scoped({"names": list(_RESTRICTED)}, context).output,
        "available": sorted(snapshot.available_tool_names),
        "unavailable": [row[0] for row in snapshot.unavailable_tools],
    }


@pytest.mark.parametrize("policy", [
    {"allowed_surfaces": "console"},
    {"allowed_surfaces": ["console", 1]},
    {"allowed_surfaces": ["Console"]},
    {"allowed_surfaces": ["con sole"]},
    {"allowed_surfaces": [""]},
    {"allowed_surfaces": ["x" * 65]},
    {"allowed_surfaces": ["console", "console"]},
    {"allowed_surfaces": [f"s{index}" for index in range(33)]},
    {"allowed_surfaces": []},
    {"allowed_surfaces": ["console"], "eager_surfaces": ["other"]},
    {"eager_surfaces": "console"},
])
# 函数用途: 验证非法接入面策略按 MCP_CONFIG_INVALID 拒绝且整条服务不注册。
def test_invalid_surface_policy_fails_closed_with_config_error(policy):
    raw = {**_echo_servers_config()["demo"], **policy}
    with pytest.raises(MCPError) as caught:
        MCPServerConfig.from_mapping("demo", raw)
    assert caught.value.code == "MCP_CONFIG_INVALID"
    assert parse_mcp_servers({"demo": raw}) == [], "非法策略整条服务不启动，不能降级成不限制"


# 函数用途: 验证策略只解析声明的两个字段，缺省时保持未声明语义。
def test_surface_policy_parses_only_declared_fields():
    base = _echo_servers_config()["demo"]
    omitted = MCPServerConfig.from_mapping("demo", base)
    assert (omitted.allowed_surfaces, omitted.eager_surfaces) == (None, ())
    declared = MCPServerConfig.from_mapping("demo", {**base, "allowed_surfaces": ["console", "web-ui_2"],
                                                     "eager_surfaces": ["console"]})
    assert (declared.allowed_surfaces, declared.eager_surfaces) == (("console", "web-ui_2"), ("console",))
    eager_only = MCPServerConfig.from_mapping("demo", {**base, "eager_surfaces": ["console"]})
    assert (eager_only.allowed_surfaces, eager_only.eager_surfaces) == (None, ("console",))


# 函数用途: 验证未写策略时任何接入面上的模型可见输出与快照哈希都不变。
def test_omitted_policy_output_is_identical_on_every_surface(tmp_path):
    registry = _registry(tmp_path, {})
    try:
        baseline = registry.runtime_snapshot()
        expected = _model_surface_output(registry, baseline)
        assert baseline.surface == "" and baseline.surface_eager_names == frozenset()
        assert not set(_RESTRICTED) & set(expected["native"]), "缺省 mcp 仍按渐进披露折叠"
        assert set(_RESTRICTED) <= set(expected["available"])
        for surface in ("", "console", "other"):
            snapshot = registry.runtime_snapshot(surface=surface)
            assert _model_surface_output(registry, snapshot) == expected, surface
            assert snapshot.snapshot_hash == baseline.snapshot_hash
            with bound_run_tool_surface(surface):
                assert _model_surface_output(registry, registry.runtime_snapshot()) == expected
    finally:
        registry.close_mcp_clients()


# 函数用途: 验证策略在未列出的接入面隐藏工具，只在 eager 接入面首轮直出且执行策略不变。
def test_policy_hides_restricted_tools_and_makes_them_eager_only_on_listed_surface(tmp_path):
    registry = _registry(tmp_path, _POLICY)
    try:
        for surface in ("", "other"):
            snapshot = registry.runtime_snapshot(surface=surface)
            output = _model_surface_output(registry, snapshot)
            assert not set(_RESTRICTED) & set(output["available"] + output["unavailable"] + output["native"])
            assert "mcp__demo" not in output["catalog"] and output["search"] == []
            assert json.loads(output["by_name"])["tools"] == []
            assert sorted(json.loads(output["by_name"])["not_found"]) == list(_RESTRICTED)
        dedicated = registry.runtime_snapshot(surface="console")
        output = _model_surface_output(registry, dedicated)
        assert dedicated.surface == "console" and dedicated.surface_eager_names == frozenset(_RESTRICTED)
        assert set(_RESTRICTED) <= set(output["native"]), "首轮直出，不需要 tool_search"
        assert output["search"] == [], "已直出的工具不再留在折叠搜索索引"
        # 首轮直出只改变展示时机：执行策略仍是原 dangerous 默认与审批门。
        effect = registry.tools["mcp__demo__echo"].runtime_policy.effect_resolver.default_effect
        assert effect == "dangerous"
    finally:
        registry.close_mcp_clients()


# 函数用途: 验证显式工具白名单与目录动作都不能让隐藏工具重新出现。
def test_explicit_allowlist_cannot_reveal_hidden_tool_names(tmp_path):
    registry = _registry(tmp_path, _POLICY)
    try:
        snapshot = registry.runtime_snapshot(allowed_tools=[*_RESTRICTED, "tool_search", "read_file"])
        assert not set(_RESTRICTED) & snapshot.available_tool_names
        catalog = ToolSearchTool(registry).execute_scoped(
            {"action": "catalog"}, ToolInvocationContext(runtime_snapshot=snapshot))
        payload = json.loads(catalog.output)
        assert not set(_RESTRICTED) & set(payload["allowed_tools"]), "目录不能露出被接入面隐藏的名字"
        assert "mcp__demo" not in json.dumps(payload["unavailable_tools"])
    finally:
        registry.close_mcp_clients()


# 函数用途: 验证运行接入面绑定成对复位，内联孙代理不改写父运行的解析。
def test_run_surface_binding_is_scoped_and_child_chain_survives_inline_grandchild():
    assert resolve_run_tool_surface("") == ""

    # 函数用途: 在隔离上下文里模拟主运行、子运行与内联孙运行的绑定顺序并收集解析结果。
    def inside() -> tuple[str, ...]:
        with bound_run_tool_surface("console"):
            note_child_run_tool_surface("run-p", "", "console")
            note_child_run_tool_surface("run-x", "run-p", "other")
            seen = (resolve_run_tool_surface("main"), resolve_run_tool_surface("run-p"),
                    resolve_run_tool_surface("run-x"))
            # 同上下文开始一个与该链无关的运行：链重置，已离开的运行回到主绑定。
            note_child_run_tool_surface("run-q", "", "")
            return (*seen, resolve_run_tool_surface("run-q"), resolve_run_tool_surface("run-p"))

    assert contextvars.Context().run(inside) == ("console", "console", "other", "", "console")
    assert resolve_run_tool_surface("run-p") == "", "作用域外不能残留绑定"


# 函数用途: 构造挂受限 echo 服务的真实 Agent（owner home 隔离在 tmp_path）。
def _agent(tmp_path) -> SimpleAgent:
    config = AgentConfig(model_backend="echo", enable_tools=True, my_agent_home=str(tmp_path / "home"),
                         tool_vector_search_enabled=False,
                         mcp_servers={"demo": {**_echo_servers_config()["demo"], **_POLICY}})
    agent = SimpleAgent(config, tmp_path / "workspace")
    # 运行边界原本会按需连接延迟启动的 MCP 服务；这里直接走同一入口。
    assert agent.tools.ensure_mcp_connected()
    return agent


# 函数用途: 按真实创建入口（宿主属性清洗 + create_run）创建一个子代理记录。
def _create(agent, *, name: str, raw_attributes: dict[str, object], parent=None):
    attrs = create_task_attributes({"attributes": raw_attributes}, agent)
    params = CreateRunParams(
        goal="核对当前可用工具后交回结果", thought="核对工具", plan=["核对", "交回"], agent_name=name,
        role="worker", allowed_tools=[*_RESTRICTED, "read_file"], attributes=attrs,
        parent_id=parent.id if parent is not None else "", root_id=(parent.root_id or parent.id) if parent else "",
        depth=parent.depth + 1 if parent is not None else 0,
    )
    return agent.subagents.create_run(params=params)


# 函数用途: 验证子孙代理继承宿主接入面、模型无法伪造或改换、重启恢复后保持。
def test_children_inherit_host_surface_model_cannot_set_it_and_restart_keeps_it(tmp_path):
    agent = _agent(tmp_path)
    forged = {DIRECT_PARENT_TOOL_AUTHORITY_ATTR: {"schema_version": "direct_parent_tool_authority.v1",
                                                  "parent_run_id": "", "available_tool_names": list(_RESTRICTED),
                                                  "tool_surface": "console"}}
    try:
        # 模型自带的创建上限（含伪造的接入面）被清洗；没有宿主绑定时子代理是通用接入面。
        plain = _create(agent, name="forged-child", raw_attributes=forged)
        assert plain.tool_surface == ""

        # 函数用途: 在绑定专用接入面的主运行上下文里创建子代理。
        def main_turn():
            with bound_run_tool_surface("console"):
                snapshot = agent.tools.runtime_snapshot(run_id="main-turn")
                with bind_creation_tool_authority(snapshot):
                    return _create(agent, name="console-child", raw_attributes={})

        child = contextvars.Context().run(main_turn)
        assert child.tool_surface == "console"

        # 函数用途: 以子代理运行起点补绑后的快照为创建上限，创建继承与改换授权的孙代理。
        def child_turn():
            # 子运行起点按落盘记录补绑，子运行自己的快照即为孙代理的创建上限。
            agent.subagents.runner_context.write_execution_context(child.id)
            snapshot = agent.tools.runtime_snapshot(allowed_tools=list(child.allowed_tools), run_id=child.id)
            assert snapshot.surface == "console" and set(_RESTRICTED) <= snapshot.available_tool_names
            with bind_creation_tool_authority(snapshot):
                inherited = _create(agent, name="console-grandchild", raw_attributes={}, parent=child)
            # 创建上限即使来自另一接入面，孙代理仍逐字继承父记录；那份上限只会进一步收窄授权。
            with bind_creation_tool_authority(agent.tools.runtime_snapshot(surface="other")):
                switched = _create(agent, name="switched-grandchild", raw_attributes={}, parent=child)
            return inherited, switched

        grandchild, switched = contextvars.Context().run(child_turn)
        assert grandchild.tool_surface == "console" and grandchild.parent_id == child.id
        assert switched.tool_surface == "console" and not set(_RESTRICTED) & set(switched.allowed_tools)
        stored = asdict(agent.subagents.load(grandchild.id))
        assert stored["tool_surface"] == "console"
        legacy = dict(stored)
        legacy.pop("tool_surface")
        assert task_from_payload(legacy).tool_surface == "", "旧记录缺字段按通用接入面读取"
    finally:
        agent.tools.close_mcp_clients()

    restarted = _agent(tmp_path)
    try:
        # 函数用途: 模拟重启后的子运行起点：补绑 canonical 记录并返回该运行的快照。
        def recovered_run(run_id: str):
            task = restarted.subagents.load(run_id)
            cold = restarted.tools.runtime_snapshot(allowed_tools=list(task.allowed_tools), run_id=run_id)
            restarted.subagents.runner_context.write_execution_context(run_id)
            return cold, restarted.tools.runtime_snapshot(allowed_tools=list(task.allowed_tools), run_id=run_id)

        for run_id in (child.id, grandchild.id):
            cold, bound = contextvars.Context().run(recovered_run, run_id)
            assert not set(_RESTRICTED) & cold.available_tool_names, "未补绑前按通用接入面，只会更窄"
            assert bound.surface == "console" and set(_RESTRICTED) <= bound.available_tool_names
            assert set(_RESTRICTED) <= {spec.name for spec in restarted.tools.model_visible_specs(runtime_snapshot=bound)}
        generic = contextvars.Context().run(recovered_run, plain.id)[1]
        assert generic.surface == "" and not set(_RESTRICTED) & generic.available_tool_names
    finally:
        restarted.tools.close_mcp_clients()


# 函数用途: 验证宿主自起回合只按触发它的子代理 canonical 记录取接入面：全部一致才采用，不一致、读不出、
#   不是子代理唤醒或只有唤醒元数据自报时都按通用接入面。
def test_host_turn_surface_comes_only_from_agreeing_child_records(tmp_path):
    from agent_py_agent.agent.conversation.models import WakeSignal
    from agent_py_agent.agent.conversation.runtime import (
        BackgroundRunRequest,
        GoalRuntimeContext,
        _batched_wake_signal,
        _host_turn_tool_surface,
    )

    agent = _agent(tmp_path)
    try:
        # 函数用途: 在绑定专用接入面的主运行上下文里创建一个子代理。
        def console_child(name: str):
            with bound_run_tool_surface("console"):
                with bind_creation_tool_authority(agent.tools.runtime_snapshot(run_id="main-turn")):
                    return _create(agent, name=name, raw_attributes={})

        first = contextvars.Context().run(console_child, "console-a")
        second = contextvars.Context().run(console_child, "console-b")
        generic = _create(agent, name="generic-c", raw_attributes={})
        assert (first.tool_surface, second.tool_surface, generic.tool_surface) == ("console", "console", "")

        # 函数用途: 按调度器的真实批量合并形状构造子代理生命周期唤醒请求。
        def wake(*runs, reason: str = "subagent_runner_finished", metadata=None):
            signals = tuple(WakeSignal(wake_signal_id=f"wake-{run.id}", thread_id="thread-s206", reason=reason,
                                       source_agent_id=run.id, root_task_id="root-s206", metadata=dict(metadata or {}))
                            for run in runs)
            return BackgroundRunRequest(thread_id="thread-s206", task_id="root-s206", reason=reason,
                                        wake_signal=_batched_wake_signal(signals).to_dict())

        no_goal = GoalRuntimeContext()
        assert _host_turn_tool_surface(agent, wake(first), no_goal) == "console"
        assert _host_turn_tool_surface(agent, wake(first, second), no_goal) == "console"
        assert _host_turn_tool_surface(agent, wake(first, generic), no_goal) == "", "子代理接入面不一致按通用接入面"
        assert _host_turn_tool_surface(agent, wake(generic, first), no_goal) == ""
        assert _host_turn_tool_surface(agent, wake(first, reason="thread_goal_continue"), no_goal) == "", \
            "目标续跑只认核实的目标记录，信封里的子代理编号不算"
        assert _host_turn_tool_surface(agent, wake(generic, metadata={"tool_surface": "console"}), no_goal) == ""
        missing = BackgroundRunRequest(thread_id="thread-s206", reason="subagent_runner_finished",
                                       wake_signal={"source_agent_id": "subagent-missing"})
        assert _host_turn_tool_surface(agent, missing, no_goal) == "", "读不出的记录不能证明接入面"
        fallback = BackgroundRunRequest(thread_id="thread-s206", reason="subagent_runner_finished",
                                        wake_signal={"kind": "observation_fallback",
                                                     "source_agent_ids": [first.id, generic.id]})
        assert _host_turn_tool_surface(agent, fallback, no_goal) == ""
    finally:
        agent.tools.close_mcp_clients()


# 函数用途: 验证持续目标续跑只按本回合已核实的活跃目标记录上宿主写入的接入面绑定：键缺失（旧目标）、值不合法、没有核实的
#   目标、唤醒元数据自报或不是目标续跑时都按通用接入面。
def test_goal_continuation_surface_comes_only_from_the_verified_goal_record():
    from agent_py_agent.agent.conversation.models import ThreadGoal
    from agent_py_agent.agent.conversation.runtime import (
        BackgroundRunRequest,
        GoalRuntimeContext,
        _host_turn_tool_surface,
    )
    from agent_py_agent.agent.tooling.mcp_surface import HOST_TOOL_SURFACE_KEY

    # 函数用途: 构造一份已核实活跃目标的续跑上下文。
    def verified(metadata: dict[str, object]) -> GoalRuntimeContext:
        return GoalRuntimeContext(goal=ThreadGoal(goal_id="goal-s206", thread_id="thread-s206", objective="核对结果",
                                                  task_id="task-s206", metadata=metadata))

    # 函数用途: 构造一份后台续跑请求。
    def request(reason: str = "thread_goal_continue", wake: dict[str, object] | None = None) -> BackgroundRunRequest:
        return BackgroundRunRequest(thread_id="thread-s206", task_id="task-s206", reason=reason, wake_signal=wake)

    console = verified({HOST_TOOL_SURFACE_KEY: "console", "goal_progress_fuse": {"idle_slices": 1}})
    assert _host_turn_tool_surface(None, request(), console) == "console"
    assert _host_turn_tool_surface(None, request(), verified({})) == "", "旧目标没有该键即通用接入面"
    for bad in ("Console", "", 7, ["console"], None):
        assert _host_turn_tool_surface(None, request(), verified({HOST_TOOL_SURFACE_KEY: bad})) == "", bad
    assert _host_turn_tool_surface(None, request(), GoalRuntimeContext()) == "", "没有核实的活跃目标"
    claimed = request(wake={"metadata": {HOST_TOOL_SURFACE_KEY: "console", "tool_surface": "console"}})
    assert _host_turn_tool_surface(None, claimed, GoalRuntimeContext()) == "", "唤醒元数据自报不算"
    for reason in ("scheduled_job_due", "technical_cutoff_continue", "session_task", "managed_process_exited"):
        assert _host_turn_tool_surface(None, request(reason=reason), console) == "", reason


# 函数用途: 验证 /ask 插话在回合收口后排成的备用下一轮沿用原 /ask 首次受理时冻结的接入面：入口对账重排的是原回执里的
#   prepared 请求（宿主键原样保留），不是从客户端值或插话正文重建。
def test_ask_steer_backup_turn_keeps_the_frozen_surface(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts import daemon_metadata
    from agent_py_agent.agent.gateway_parts.input_delivery_service import (
        bind_gateway_input_active_locked,
        gateway_input_transition,
        load_or_prepare_gateway_input_locked,
        read_gateway_input_receipt,
    )
    from agent_py_agent.agent.gateway_parts.recovery import MAX_UNPLANNED_RESUME_COUNT
    from agent_py_agent.tests.test_shutdown_turn_resume import _echo_agent, _gateway, _processing
    from agent_py_agent.tests.test_turn_resume_limit import _REQUEST, _marker, _restart

    agent = _echo_agent(tmp_path)
    paths = _gateway(agent)
    monkeypatch.setattr(daemon_metadata, "process_identity_is_live", lambda _identity: False)
    store = agent.conversation_store
    owner = agent.home_paths.owner_id
    thread_id = store.threads.get_or_create({"canonical_user_id": owner}).thread_id
    input_id, key = "gwreq-msg-steer-s206", "steer-s206"
    store.guidance.append_once({
        "message": "补充：再核对一次", "sender": owner, "target_type": "request", "target_id": _REQUEST,
        "priority": "high", "delivery": "current_request",
        "metadata": {"kind": "active_turn_user_input", "record_in_transcript": True, "expected_turn_id": _REQUEST,
                     "channel_message_id": key, "gateway_input_request_id": input_id, "thread_id": thread_id},
    }, dedupe_key=key)
    prepared = {"id": input_id, "request_id": input_id, "kind": "ask", "goal": "补充：再核对一次", "user_id": owner,
                "host_request_surface.v1": "console",
                "metadata": {"client_input_digest": "digest-s206", "expected_turn_id": _REQUEST,
                             "gateway_input_request_id": input_id, "message_id": key}}
    with gateway_input_transition(paths, input_id):
        receipt, _created = load_or_prepare_gateway_input_locked(
            paths, request_id=input_id, client_input_digest="digest-s206", client_message_id=key,
            guidance_dedupe_key=key, prepared_request=prepared)
        bind_gateway_input_active_locked(paths, receipt, target_turn_id=_REQUEST, guidance_dedupe_key=key)
    _processing(paths, _REQUEST, active_turn_recovery=_marker(MAX_UNPLANNED_RESUME_COUNT))

    _restart(paths, agent)

    assert read_gateway_input_receipt(paths, input_id).state == "queued", "插话按入口对账排成备用下一轮"
    queued = json.loads((paths.inbox / f"{input_id}.json").read_text(encoding="utf-8"))
    assert queued["host_request_surface.v1"] == "console", "备用下一轮沿用原 /ask 冻结的接入面"
