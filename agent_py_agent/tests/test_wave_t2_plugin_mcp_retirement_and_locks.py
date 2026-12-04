"""覆盖退场隔离、跨 owner 锁竞争和输入唤醒交接。"""

import json
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends import get_backend
from agent_py_agent.agent.capability.skill_learning_budget import admit_learning_attempt
from agent_py_agent.agent.capability.skill_learning_request import build_learning_request
from agent_py_agent.agent.capability.skill_learning_store import SkillLearningStore
from agent_py_agent.agent.common.json_io import locked_json_path, read_json_object_report
from agent_py_agent.agent.conversation.input_dependencies import (
    InputDependencyAccess,
    arm_input_dependency,
    create_input_dependency,
    input_dependency_path,
)
from agent_py_agent.agent.conversation.runtime import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
)
from agent_py_agent.agent.conversation.tool_approval_scope import tool_approval_scope
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.owner_scoped_pool import _config_with_owner
from agent_py_agent.agent.plugin_activation_ref import PluginActivationRef
from agent_py_agent.agent.plugin_runtime import PluginMCPClient, PluginProxyTool, plugin_tool_name
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.tooling import mcp_client, plugin_registration, process_session_cleanup
from agent_py_agent.agent.tooling.background_process_launch import (
    BackgroundLaunchError,
    BackgroundLaunchRequest,
    _reservation,
    _StartupAuthorityTimeout,
)
from agent_py_agent.agent.tooling.mcp_client import MCPServerConfig, MCPStdioClient
from agent_py_agent.agent.tooling.models import (
    EffectResolverPolicy,
    ToolModelSpec,
    ToolRuntimePolicy,
)
from agent_py_agent.agent.tooling.process_cleanup_evidence import process_cleanup_reference
from agent_py_agent.agent.tooling.process_registry import ProcessTerminationReceipt
from agent_py_agent.agent.tooling.process_scope import ProcessAccessScope, ProcessExecutionScope
from agent_py_agent.agent.tooling.process_session_cleanup import (
    ProcessSessionCleanup,
    ProcessSessionCleanupError,
)
from agent_py_agent.agent.tooling.process_session_records import ACTIVATION_PROCESS_SESSION_SCHEMA
from agent_py_agent.agent.tooling.process_session_store import (
    ProcessSessionStore,
    process_session_store_root,
)
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home
from agent_py_agent.tests.test_mcp_client import _ECHO_SERVER
from agent_py_agent.tests.test_skill_learning import _ctx

_LOCAL = OwnerIdentity.local_main()
_FEISHU = OwnerIdentity.provider_user("feishu", "wave-t2")
_OWNER_IDENTITIES = [_LOCAL, _FEISHU]
_WAIT = 5


def _agent(tmp_path, owner, **settings):
    config = AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home"),
                         prompt_files=[], **settings)
    if owner != _LOCAL:
        config = _config_with_owner(config, owner)
    agent = SimpleAgent(config, tmp_path, defer_mcp_connect=True)
    agent.backend = get_backend("echo", config)
    return agent


def _assert_notice(caplog, client, code, subject):
    [notice] = [record for record in caplog.records if getattr(record, "code", "") == code]
    assert notice.subject == subject
    assert notice.effect_outcome == "not_started"
    assert "Gateway" in notice.next_action
    assert (client.publication.status, client.publication.code) == ("unavailable", code)
    [detail] = client.publication.notices
    assert (detail["subject"], detail["effect_outcome"], detail["next_action"]) == (
        subject, "not_started", notice.next_action,
    )


@pytest.mark.parametrize("stop_raises", [False, True], ids=["unconfirmed", "exception"])
def test_plugin_retirement_leaves_turn_and_new_healthy_plugin_available(tmp_path, monkeypatch, caplog, stop_raises):
    def installation(plugin_id, activation_id):
        return SimpleNamespace(
            activation_id=activation_id, enabled=True, activation=None, revision=1,
            manifest=SimpleNamespace(plugin_id=plugin_id, is_content_only=False, has_mcp_runtime=False),
        )

    original = installation("retiring-plugin", "original")
    replacement = installation("retiring-plugin", "replacement")
    healthy = installation("healthy-plugin", "healthy")
    rows = [original]
    created = []

    class Client(PluginMCPClient):
        def __init__(self, owner, installation, **kwargs):
            plugin_id = installation.manifest.plugin_id
            MCPStdioClient.__init__(self, MCPServerConfig(name=plugin_id, command=sys.executable))
            self.installation = installation
            self.activation_ref = SimpleNamespace(
                scope=SimpleNamespace(activation_id=installation.activation_id),
                available=lambda: True,
            )
            self.lazy = True
            self.drift = False
            self.stops = 0
            self.cleanup_ready = True
            spec = ToolModelSpec(plugin_tool_name(plugin_id, "probe"), "测试工具", {"type": "object"})
            policy = ToolRuntimePolicy(EffectResolverPolicy(default_effect="read_only"))
            self.pack_tools = (PluginProxyTool(self, "probe", spec, policy),)
            self.validated_tools = ()
            created.append(self)

        def require_settled_previous_resources(self):
            pass

        def idle_stop_if_due(self, now, seconds):
            pass

        def stop(self):
            self.stops += 1
            if self.cleanup_ready:
                return MCPStdioClient.stop(self)
            if stop_raises:
                raise OSError("暂时无法读取原进程回执")
            return ProcessTerminationReceipt("unknown", False, None, 0)

    monkeypatch.setattr(plugin_registration, "PluginMCPClient", Client)
    monkeypatch.setattr(plugin_registration, "_discover_plugin_manifests", lambda owner: (tuple(rows), ()))
    agent = _agent(tmp_path, _LOCAL, enable_plugins=True, enable_tools=True, plugin_process_sandbox=False)
    registry = agent.tools
    retiring_name = plugin_tool_name("retiring-plugin", "probe")
    healthy_name = plugin_tool_name("healthy-plugin", "probe")
    try:
        assert agent.home_paths.owner_id == "local/main"
        registry.prepare_for_run()
        [old] = created
        assert registry.tools[retiring_name].client is old
        old.cleanup_ready = False
        rows[:] = [replacement, healthy]

        for turn in (1, 2):
            result = agent.run(f"独立回合 {turn}", save=False, allowed_tools=["read_file"])
            assert "echo 后端" in result.response
            assert old.stops == turn and old._registry_policy_retiring
            assert retiring_name not in registry.tools and "read_file" in registry.tools
            assert registry.tools[healthy_name].client is created[1]
            assert [client.installation for client in created] == [original, healthy]
        _assert_notice(caplog, old, "PLUGIN_RETIREMENT_UNCONFIRMED", "retiring-plugin")

        old.cleanup_ready = True
        registry.prepare_for_run()
        assert old.stops == 3 and old.is_closed()
        assert old not in registry._mcp_clients
        assert [client.installation for client in created] == [original, healthy, replacement]
        assert registry.tools[retiring_name].client is created[2]
        assert registry.tools[healthy_name].client is created[1]
    finally:
        for client in created:
            client.cleanup_ready = True
        registry.close_mcp_clients()


@pytest.mark.parametrize("failure_class", [BackgroundLaunchError, ProcessSessionCleanupError])
def test_stop_retries_exact_cached_launch_cleanup(tmp_path, monkeypatch, failure_class):
    owner = ensure_owner_home(tmp_path / "home", _LOCAL)
    activation = PluginActivationRef.from_owner(owner, "wave-t2-plugin", "a" * 64)
    config = MCPServerConfig(name="wave-t2-plugin", command=sys.executable)
    client = MCPStdioClient(config, activation=activation)
    record = {"schema": ACTIVATION_PROCESS_SESSION_SCHEMA, "session_id": "bg-wave-t2"}
    failure = (failure_class(OSError(), record, False)
               if failure_class is BackgroundLaunchError else failure_class(OSError(), record, (), False))
    client._launch_failure = failure
    calls = []
    receipts = [ProcessSessionCleanup(record, False), ProcessSessionCleanup(record, True)]

    def cleanup(store, selected, *, host_process=None):
        calls.append(selected)
        assert selected is record
        assert host_process is None
        assert store.root == process_session_store_root(owner.home_dir, owner.home_dir)
        return receipts[len(calls) - 1]

    monkeypatch.setattr(mcp_client, "stop_process_session", cleanup)
    assert not client.stop().confirmed
    assert client._launch_failure is failure
    assert client.stop() == receipts[1]
    assert client._launch_failure is None
    assert client.stop().confirmed and calls == [record, record]


def _managed_launch_reservation(tmp_path):
    owner = ensure_owner_home(tmp_path / "home", _LOCAL)
    activation = PluginActivationRef.from_owner(owner, "wave-t2-plugin", "a" * 64)
    config = MCPServerConfig(name="wave-t2-plugin", command=sys.executable)
    client = MCPStdioClient(config, activation=activation)
    root = process_session_store_root(owner.home_dir, owner.home_dir)
    request = BackgroundLaunchRequest(
        argv=[sys.executable, "-c", "pass"],
        command="wave-t2-plugin",
        cwd=owner.home_dir,
        log_path=None,
        env={},
        max_log_bytes=0,
        store_root=root,
        access_scope=ProcessAccessScope(owner.owner_id, "", str(owner.home_dir)),
        execution_scope=ProcessExecutionScope(owner_home=str(owner.home_dir)),
        stop_on_launcher_exit=True,
        io_mode="stdio",
        activation=activation,
        retain_until_consumed=True,
    )
    return client, ProcessSessionStore(root), _reservation(request, "bg-wave-t2-durable")


def test_launch_cleanup_replays_previous_and_uncommitted_birth_obligations(tmp_path, monkeypatch):
    client, store, reserved = _managed_launch_reservation(tmp_path)
    leader = (29101, "synthetic-leader-birth")
    prior_child = (29102, "synthetic-prior-child-birth")
    new_child = (29103, "synthetic-new-child-birth")
    record = store.write({**reserved, "pid": leader[0], "pid_birth_token": leader[1]})
    session_id = record["session_id"]

    def unresolved(identity):
        pid, birth = identity
        return ProcessTerminationReceipt(
            "SIGTERM", False, None, 2, (pid,), tree_observation_complete=True,
            unresolved_instances=({"pid": pid, "birth_token": birth},),
        )

    error = OSError("原启动清理证据未提交")
    cached = ProcessSessionCleanupError(error, record, (unresolved(prior_child),), False)
    client._launch_failure = BackgroundLaunchError(error, record, False, cached.report)
    seen = []
    alive = {prior_child, new_child}

    def terminated(pid, birth):
        assert (pid, birth) in {leader, prior_child, new_child}
        return (pid, birth) not in alive

    def terminate_instances(current, host_process):
        assert current["pid"] == leader[0] and host_process is None
        return (ProcessTerminationReceipt("already_exited", True, 0, 1, tree_observation_complete=True),)

    def durable_identities(current):
        cleanup = current.get("termination", {}).get("cleanup", {})
        return {(item["pid"], item["birth_token"]) for item in cleanup.get("unresolved_instances", ())}

    def stop_from_canonical_store(original_store, selected, *, host_process=None):
        assert original_store.root == store.root
        assert selected["session_id"] == session_id
        current = ProcessSessionStore(store.root).load(session_id).record
        seen.append(durable_identities(current))
        if len(seen) == 1:
            assert seen[0] == {prior_child}
            # 第一次重试已见到另一进程实例，但持久化终止回执失败。
            raise ProcessSessionCleanupError(OSError("回执写入暂时失败"), current, (unresolved(new_child),), False)
        assert seen[-1] == {prior_child, new_child}
        return process_session_cleanup.stop_process_session(original_store, selected, host_process=host_process)

    monkeypatch.setattr(mcp_client, "stop_process_session", stop_from_canonical_store)
    monkeypatch.setattr(process_session_cleanup, "_process_instance_terminated", terminated)
    monkeypatch.setattr(process_session_cleanup, "_terminate_frozen_instances", terminate_instances)
    with pytest.raises(ProcessSessionCleanupError):
        client.stop()
    assert durable_identities(store.load(session_id).record) == {prior_child}
    assert not client.stop().confirmed and client._launch_failure is not None
    assert durable_identities(store.load(session_id).record) == {prior_child, new_child}

    alive.clear()
    assert client.stop().confirmed and client._launch_failure is None
    settled = store.load(session_id).record
    assert settled["termination"]["cleanup"]["confirmed"] and not durable_identities(settled)
    assert len(seen) == 3


def test_launch_cleanup_seals_reaped_zero_pid_reservation(tmp_path):
    client, store, reserved = _managed_launch_reservation(tmp_path)
    record = store.write(reserved)
    assert (record["pid"], record["child_pid"], record["status"]) == (0, 0, "starting")
    assert not record["child_launch_started"] and not record["handoff_confirmed"]
    # 原启动超时分支只留下同一托管句柄的完整收树回执，交接前的进程号仍为零。
    with subprocess.Popen([sys.executable, "-c", "pass"]) as process:
        assert process.wait(timeout=_WAIT) == 0
        error = _StartupAuthorityTimeout("原启动事务超时")
        receipt = ProcessTerminationReceipt("already_exited", True, 0, 1, tree_observation_complete=True)
        cleanup = ProcessSessionCleanupError(error, record, (receipt,), False)
        client._launch_failure = BackgroundLaunchError(error, record, False, cleanup.report, process=process)
        result = client.stop()
    assert result.confirmed and client._launch_failure is None
    saved = store.load(record["session_id"]).record
    assert (saved["pid"], saved["child_pid"], saved["status"]) == (0, 0, "not_started")
    assert not saved["child_launch_started"] and not saved["handoff_confirmed"]
    assert saved["termination"]["confirmed"] and saved["termination"]["cleanup"]["confirmed"]


@pytest.mark.parametrize("consumed", [False, True], ids=["confirmed-row", "consumed-row"])
def test_cached_launch_cleanup_can_use_independent_release_after_exact_child_exits(tmp_path, monkeypatch, consumed):
    client, store, reserved = _managed_launch_reservation(tmp_path)
    host = (29201, "synthetic-host-birth")
    child = (29202, "synthetic-child-birth")
    record = store.write({
        **reserved, "pid": host[0], "pid_birth_token": host[1],
        "child_pid": child[0], "child_pid_birth_token": child[1],
        "child_launch_started": True, "started_at": time.time(), "status": "running",
    })
    settled = store.write({
        **record, "stop_requested": True, "status": "killed", "finished_at": time.time(),
        "termination": {"cleanup": {"confirmed": True, "instances": []}},
    })
    if consumed:
        with store.transaction() as txn:
            txn.consume_cleanup((process_cleanup_reference(settled),))

    cached = ProcessTerminationReceipt(
        "SIGTERM", False, None, 2, (child[0],), tree_observation_complete=True,
        unresolved_instances=({"pid": child[0], "birth_token": child[1]},),
    )
    client._launch_failure = ProcessSessionCleanupError(OSError(), record, (cached,), False)
    child_gone = False

    def terminated(pid, birth):
        assert (pid, birth) in {host, child}
        return (pid, birth) == host or child_gone

    monkeypatch.setattr(mcp_client, "_process_instance_terminated", terminated)
    monkeypatch.setattr(process_session_cleanup, "_process_instance_terminated", terminated)
    monkeypatch.setattr(process_session_cleanup, "_terminate_frozen_instances", lambda *args: ())
    receipt = client.stop()
    assert not receipt.confirmed and not receipt.authority_missing

    child_gone = True
    receipt = client.stop()
    assert receipt.authority_missing is consumed
    assert receipt.confirmed is not consumed


@pytest.mark.parametrize("owner", _OWNER_IDENTITIES, ids=["tui", "feishu"])
@pytest.mark.parametrize("stop_raises", [False, True], ids=["unconfirmed", "exception"])
def test_mcp_hot_change_retries_only_unconfirmed_server(tmp_path, monkeypatch, caplog, owner, stop_raises):
    def server(generation):
        return {"command": sys.executable, "args": ["-c", _ECHO_SERVER, generation],
                "connect_timeout": 10, "timeout": _WAIT}

    initial, replacement, healthy = server("initial"), server("replacement"), server("healthy")
    selected = {"retiring": initial}
    agent = _agent(tmp_path, owner, mcp_servers=selected, enable_plugins=False, enable_tools=True)
    registry = agent.tools
    retiring_tool = "mcp__retiring__echo"
    healthy_tool = "mcp__healthy__echo"
    try:
        assert registry.operation_owner_id == ensure_owner_home(tmp_path / "home", owner).owner_id
        registry.prepare_for_run_and_wait()
        [old] = registry._mcp_clients
        assert registry.tools[retiring_tool].client is old
        assert registry._mcp_servers_state[0]["retiring"] == initial
        attempts = []
        stop = old.stop

        def unsettled():
            attempts.append(old)
            if stop_raises:
                raise OSError("暂时无法读取 MCP 进程回执")
            return ProcessTerminationReceipt("unknown", False, None, 0)

        # 改动可信宿主配置，仍经原 prepare、stdio 握手和工具发布链装配健康服务。
        agent.config.mcp_servers = {"retiring": replacement, "healthy": healthy}
        with monkeypatch.context() as patch:
            patch.setattr(old, "stop", unsettled)
            for turn in (1, 2):
                registry.prepare_for_run_and_wait()
                assert len(attempts) == turn
                assert old in registry._mcp_clients and old._registry_policy_retiring
                assert retiring_tool not in registry.tools
                assert registry._mcp_servers_state[0] == {"retiring": initial, "healthy": healthy}
                proxy = registry.tools[healthy_tool]
                result = proxy.client.call_tool("echo", {"text": "健康服务"}, transport=proxy.transport)
                assert result["isError"] is False and result["content"] == "健康服务"
                assert "read_file" in registry.runtime_snapshot(allowed_tools=["read_file"]).available_tool_names
            _assert_notice(caplog, old, "MCP_RETIREMENT_UNCONFIRMED", "retiring")
        healthy_client = registry.tools[healthy_tool].client

        def confirm():
            attempts.append(old)
            return stop()

        monkeypatch.setattr(old, "stop", confirm)
        registry.prepare_for_run_and_wait()
        assert len(attempts) == 3 and old not in registry._mcp_clients
        assert registry.tools[retiring_tool].client is not old
        assert registry.tools[healthy_tool].client is healthy_client
        assert registry._mcp_servers_state[0] == {"retiring": replacement, "healthy": healthy}
    finally:
        registry.close_mcp_clients()


@pytest.mark.parametrize("slow_owner", _OWNER_IDENTITIES, ids=["tui-slow", "feishu-slow"])
def test_skill_owner_contention_leaves_peer_free_and_global_lock_bounded(tmp_path, monkeypatch, slow_owner):
    root = tmp_path / "home"
    peer_owner = _FEISHU if slow_owner == _LOCAL else _LOCAL

    def store_for(identity):
        owner = ensure_owner_home(root, identity)
        return SkillLearningStore(owner.skill_learning_dir, owner.home_dir / "skills")

    slow, peer = store_for(slow_owner), store_for(peer_owner)

    def queue(store, run_id, owner):
        request = build_learning_request(_ctx(run_id, source="tui" if owner == _LOCAL else "feishu"), 3)
        assert store.enqueue(request) == "queued"
        [path] = store.pending_requests()
        return path, store.read_request(path)

    def admit(store, queued):
        return admit_learning_attempt(store, *queued, root=root, global_limit=10, owner_limit=10)

    slow_request = queue(slow, "slow-run", slow_owner)
    peer_request = queue(peer, "peer-run", peer_owner)
    entered = Event()
    state_lock = slow.state_lock

    def enter_state_lock(*args, **kwargs):
        entered.set()
        return state_lock(*args, **kwargs)

    monkeypatch.setattr(slow, "state_lock", enter_state_lock)
    with ThreadPoolExecutor(max_workers=2) as pool:
        with state_lock():
            slow_result = pool.submit(admit, slow, slow_request)
            assert entered.wait(_WAIT)
            assert pool.submit(admit, peer, peer_request).result(timeout=_WAIT) == ""
            assert not slow_result.done()
        assert slow_result.result(timeout=_WAIT) == ""

        global_path = root / "data" / "skill_learning_budget.json"
        before = json.loads(global_path.read_bytes())
        assert before["calls"] == 2 and before["pending"] == {}
        # 另一 owner 的新请求遇到真正的部署锁竞争时只等一个存储时间片。
        peer.discard_request(peer_request[0])
        next_request = queue(peer, "peer-next", peer_owner)
        with locked_json_path(global_path):
            assert pool.submit(admit, peer, next_request).result(timeout=1) == "busy"
            assert peer.read_request(next_request[0])["stage"] == 0
            assert json.loads(global_path.read_bytes()) == before
            assert peer.load_registry().daily_calls == 1
        assert admit(peer, next_request) == ""
        assert peer.load_registry().daily_calls == 2
        assert json.loads(global_path.read_bytes())["calls"] == 3


@pytest.mark.parametrize("owner", _OWNER_IDENTITIES, ids=["tui", "feishu"])
def test_input_deadline_survives_transient_successor_read(tmp_path, monkeypatch, owner):
    agent = _agent(tmp_path, owner, enable_plugins=False)
    store = agent.conversation_store
    repo = agent.subagents.runtime_db
    channel, user_id = ("chat", "local-agent") if owner == _LOCAL else ("feishu", owner.owner_id)
    thread = store.threads.get_or_create({
        "canonical_user_id": user_id, "channel": channel, "owner_id": agent.home_paths.owner_id,
        "channel_conversation_id": f"{channel}-wave-t2", "channel_user_id": user_id,
    })
    task_id = "wave-t2-input-task"
    store.tasks.bind({"thread_id": thread.thread_id, "task_id": task_id, "goal": "等待两个输入", "status": "active"})
    store.tasks.select_workspace_task({"thread_id": thread.thread_id, "task_id": task_id})
    claim = store.claims.acquire({"thread_id": thread.thread_id, "task_id": task_id, "reason": "thread_goal_continue"})
    assert claim["claim_id"]
    scope = tool_approval_scope(agent, task_id)
    assert scope.active
    now = time.time()
    first, second = now + 60, now + 180
    for input_id, expiry in (("first", first), ("second", second)):
        create_input_dependency(agent, scope, input_id=input_id, provider="synthetic", expires_at=expiry)
        arm_input_dependency(agent, input_id)
    [initial] = repo.input_deadline_wakes(task_id)
    assert initial["next_due_at"] == first
    wake_id = initial["wake_id"]

    load_report = store.tasks.load_report
    reconcile = InputDependencyAccess.reconcile
    reconciled_tasks = []
    failures = []

    def reconcile_before_successor(inputs, task_id, **kwargs):
        result = reconcile(inputs, task_id, **kwargs)
        reconciled_tasks.append(task_id)
        return result

    def fail_once_on_successor(*args, **kwargs):
        link, error = load_report(*args, **kwargs)
        if (reconciled_tasks == [task_id] and link is not None
                and link.input_dependency_refs == ("second",) and not failures):
            failures.append(link.task_id)
            return None, {"error_type": "TimeoutError"}
        return link, error

    monkeypatch.setattr(InputDependencyAccess, "reconcile", reconcile_before_successor)
    monkeypatch.setattr(store.tasks, "load_report", fail_once_on_successor)
    runtime = BackgroundMainAgentRuntime(agent=agent, store=store)
    scheduler = BackgroundMainAgentScheduler({"runtime": runtime, "store": store})
    scheduler._consume_due_wake_queue(now=first + 1)
    assert failures == [task_id]
    interrupted = repo.read_runtime_wake(wake_id)
    assert interrupted is not None
    assert interrupted["status"] == "pending" and interrupted["next_due_at"] == first
    assert first + 1 < interrupted["retry_after"] < second

    scheduler._consume_due_wake_queue(now=interrupted["retry_after"])
    [deadline] = repo.input_deadline_wakes(task_id)
    assert deadline["wake_id"] == wake_id
    assert (deadline["next_due_at"], deadline["status"], deadline["retry_after"]) == (second, "pending", 0)
    for input_id, status in (("first", "expired"), ("second", "pending")):
        report = read_json_object_report(input_dependency_path(agent, input_id), context="wave-t2")
        assert report.payload["status"] == status
    assert failures == [task_id]
