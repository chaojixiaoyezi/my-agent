"""收窄工具权限只改变本轮授权，不能更换或丢失原属主的网络和凭据检查。"""

import json
import time
from unittest.mock import Mock

import pytest

from agent_py_agent.agent.backends.base import EchoBackend, ModelResponse
from agent_py_agent.agent.conversation import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
)
from agent_py_agent.agent.conversation.channels import FakeDeliveryService
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.tooling.web import WebFetchTool
from agent_py_agent.agent.user_space import task_credential_http, task_credentials
from agent_py_agent.agent.user_space.owner_policy import owner_network_scope
from agent_py_agent.agent.user_space.task_credential_storage import CredentialInputError


@pytest.fixture
def missing_service(monkeypatch):
    def unavailable(owner, reference, request, *, send):
        raise CredentialInputError("CREDENTIAL_INPUT_UNAVAILABLE", "合成引用不存在", stage="credential_use")

    service = Mock(side_effect=unavailable)
    legacy = Mock(side_effect=AssertionError("不应退回旧解析器"))
    monkeypatch.setattr(task_credential_http, "credential_authenticated_request", service)
    monkeypatch.setattr(task_credentials, "credential_headers", legacy)
    yield service
    legacy.assert_not_called()


@pytest.fixture(params=["local", "feishu"])
def agent(request, tmp_path, monkeypatch, missing_service):
    dns = Mock(return_value=())
    transport = Mock(side_effect=AssertionError("拒绝前不应进入传输"))
    init = WebFetchTool.__init__

    def offline_init(tool, **options):
        init(tool, **options)
        tool.resolver = dns
        tool.raw_fetcher = transport

    monkeypatch.setattr(WebFetchTool, "__init__", offline_init)
    local = request.param == "local"
    instance = SimpleAgent(AgentConfig(
        model_backend="echo", my_agent_home=str(tmp_path / "home"),
        enable_plugins=False, enable_subagents=False, mcp_servers={}, extension_plugins=[],
        prompt_files=[], max_tool_rounds=3, orphan_supervision_interval_seconds=0,
        my_agent_owner_provider=request.param, my_agent_owner_kind="main" if local else "user",
        my_agent_owner_id="main" if local else "ou_fixture",
    ), tmp_path / "workspace")
    instance.delivery_service = FakeDeliveryService()
    try:
        yield instance
    finally:
        instance.scheduler_service.monitor_pool.shutdown()
        instance.tools.close_mcp_clients()
        dns.assert_not_called()
        transport.assert_not_called()


def _narrow(registry, root):
    return registry.with_access_policy(
        access_mode="restricted", path_access_mode="normal", owner_scope_root=str(root),
    )


def test_owner_binding_survives_permission_view(agent):
    base = agent.tools
    web = base.tools["web_fetch"]
    assert web.network_agent is agent
    assert callable(web.credential_authenticator) and callable(web.credential_resolver)
    view = _narrow(base, agent.home_paths.owner_home_dir)
    try:
        fresh = view.tools["web_fetch"]
        assert view is not base and fresh is not web
        assert view.operation_owner_id == base.operation_owner_id
        assert view.operation_store is base.operation_store
        assert view._mcp_catalog_owner is base and view._mcp_borrowed
        assert fresh.network_agent is web.network_agent
        assert fresh.credential_authenticator is web.credential_authenticator
        assert fresh.credential_resolver is web.credential_resolver
        snapshot = view.runtime_snapshot(allowed_tools=["read_file"], run_id="restricted")
        assert "web_fetch" not in snapshot.available_tool_names
        assert _narrow(view, agent.home_paths.owner_home_dir) is view
    finally:
        view.close_mcp_clients()
    assert base.tools["web_fetch"] is web and not base._mcp_closed.is_set()


@pytest.mark.parametrize("change", ["owner", "store", "source_agent", "source_authenticator"])
def test_changed_authority_is_not_bound_or_borrowed(agent, monkeypatch, change):
    registry = agent.tools
    original = registry.tools["web_fetch"]
    leases = registry._mcp_borrow_count[0]
    if change == "owner":
        monkeypatch.setattr(registry, "operation_owner_id", "different-owner")
    elif change == "store":
        monkeypatch.setattr(registry, "operation_store", object())
    elif change == "source_agent":
        monkeypatch.setattr(original, "network_agent", object())
    else:
        monkeypatch.setattr(original, "credential_authenticator", None)
    with pytest.raises(PermissionError):
        _narrow(registry, agent.home_paths.owner_home_dir)
    assert registry._mcp_borrow_count[0] == leases


class _Echo(EchoBackend):
    name = "synthetic-local"
    context_window_tokens = 200000

    def __init__(self, arguments):
        self.arguments = arguments
        self.calls = 0

    def generate(self, prompt, on_chunk=None, tools=None, messages=None, **kwargs):
        self.calls += 1
        if self.calls == 1:
            return ModelResponse(text="", backend=self.name, tool_use_blocks=[{
                "id": "fixture", "name": "web_fetch", "input": dict(self.arguments),
            }])
        return ModelResponse(text="本次未发送请求。", backend=self.name)


def _run_existing_rule(agent, source, arguments):
    store = agent.conversation_store
    repo = agent.scheduler_repository
    service = agent.scheduler_service
    service.monitor_jitter_window_seconds = 0
    runtime = BackgroundMainAgentRuntime(agent=agent, store=store, channels=agent.delivery_service)
    scheduler = BackgroundMainAgentScheduler({"runtime": runtime, "store": store, "scheduler_service": service})
    schedule = {"kind": "every", "every_seconds": 600, "anchor_at": time.time() + 7200, "timezone": "UTC"}
    # 这里只验证存量规则执行，非公开新建界面。
    job, _ = repo.create_job(SchedulerJobCreateRequest(
        name="合成监控", prompt="合成检查", thread_id=source.thread_id, schedule=schedule,
        delivery={"mode": "local"}, source_request_id="local-fixture",
        rules=[{"id": "sample", "name": "合成", "schedule": schedule, "use_llm": False,
                "tool": {"name": "web_fetch", "arguments": dict(arguments)}}],
    ))
    reserved = repo.reserve_manual_run(job["job_id"])
    now = max(time.time(), reserved["dispatch_after"]) + 1
    service.enqueue_ready_runs(now=now)
    scheduler.tick_thread(reserved["thread_id"], now=now)
    rows, errors = repo.history(job_id=job["job_id"])
    assert not errors and len(rows) == 1
    return rows[0]["error_code"]


def _disable_network(agent):
    # 在生成本轮快照后撤回授权，验证工具仍会读取原空间的实时开关。
    assert owner_network_scope(agent)[0]
    path = agent.home_paths.owner_permissions_json
    policy = json.loads(path.read_text(encoding="utf-8"))
    policy["network"]["enabled"] = False
    path.write_text(json.dumps(policy), encoding="utf-8")
    assert not owner_network_scope(agent)[0]


@pytest.mark.parametrize("entry", ["rule", "model"])
@pytest.mark.parametrize("expected", ["CREDENTIAL_INPUT_UNAVAILABLE", "NETWORK_ACCESS_DISABLED"])
def test_restricted_turn_refuses_before_network(agent, monkeypatch, missing_service, entry, expected):
    local = agent.home_paths.owner_provider == "local"
    actor = "local" if local else "ou_fixture"
    source = agent.conversation_store.threads.get_or_create({
        "channel": "tui" if local else "feishu", "channel_conversation_id": "local" if local else "oc_fixture",
        "channel_user_id": actor, "canonical_user_id": actor, "owner_id": agent.home_paths.owner_id,
        "owner_home": str(agent.home_paths.owner_home_dir),
    })
    arguments = {"url": "https://example.invalid/api"}
    if expected == "CREDENTIAL_INPUT_UNAVAILABLE":
        arguments["credential_ref"] = "cred_" + "a" * 32
    backend = _Echo(arguments)
    agent.backend = backend
    original = agent.tools.tools["web_fetch"]
    execute = WebFetchTool.execute_scoped
    outcomes = []

    def observe(tool, params, context):
        registered = context.runtime_snapshot.runtime("web_fetch").handler
        assert registered is not original
        assert tool.network_agent is registered.network_agent is original.network_agent is agent
        assert tool.credential_authenticator is original.credential_authenticator
        assert tool.credential_resolver is original.credential_resolver
        if expected == "NETWORK_ACCESS_DISABLED":
            _disable_network(agent)
        outcome = execute(tool, params, context)
        outcomes.append(outcome)
        return outcome

    monkeypatch.setattr(WebFetchTool, "execute_scoped", observe)
    agent.config.access_mode = "restricted"
    if entry == "rule":
        assert _run_existing_rule(agent, source, arguments) == expected
        assert backend.calls == 0
    else:
        agent.run("合成检查", save=False, allowed_tools=["web_fetch"], request_id="synthetic-turn",
                  task_attributes={"conversation_thread_id": source.thread_id})
        assert backend.calls >= 1
    assert agent.tools.tools["web_fetch"] is original
    assert len(outcomes) == 1 and not outcomes[0].ok and outcomes[0].error_code == expected
    if expected == "CREDENTIAL_INPUT_UNAVAILABLE":
        missing_service.assert_called_once()
        owner, reference, request = missing_service.call_args.args
        assert owner is agent and reference == arguments["credential_ref"] and request.url == arguments["url"]
        assert outcomes[0].effect_outcome == "not_started"
    else:
        missing_service.assert_not_called()
