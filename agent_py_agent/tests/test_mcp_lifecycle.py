"""MCP 生命周期的确定性交错与临时进程组件测试；不属于真实 TUI 或模型验收。"""
from __future__ import annotations

import gc
import json
import os
import signal
import threading
import time
import weakref
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.tooling import mcp_client, mcp_protocol, mcp_registration, mcp_transport
from agent_py_agent.agent.tooling.mcp_client import MCPError, MCPStdioClient
from agent_py_agent.agent.tooling.mcp_registration import refresh_registered_mcp_client
from agent_py_agent.agent.tooling.process_registry import (
    ProcessTerminationReceipt,
    _process_instance_terminated,
    capture_process_birth_token,
    terminate_process_tree,
)
from agent_py_agent.agent.tooling.registry import ToolRegistry, ToolRegistryParams
from agent_py_agent.tests.support.slice_clock import module_clock
from agent_py_agent.tests.test_mcp_client import _ECHO_SERVER, _HANG_ON_CALL_SERVER, _config


# LLM: 组件测试线程只运行传入的被测操作；异常原样留给断言，join 必须由测试显式完成。
# 函数用途: 记录并发操作的返回值和错误，避免线程内断言失败被测试忽略。
def _run_thread(action):
    values, errors = [], []

    def invoke():
        try:
            values.append(action())
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=invoke, daemon=True)
    thread.start()
    return thread, values, errors


def _joined_failure(thread, errors, code="MCP_CONNECTION_CLOSED"):
    thread.join(5)
    assert not thread.is_alive()
    assert len(errors) == 1 and isinstance(errors[0], MCPError)
    assert errors[0].code == code


@pytest.mark.parametrize("queue", ["request_lock", "write_lock"])
def test_stop_rejects_queued_request_without_sending(queue, tmp_path):
    observed = tmp_path / "calls"
    script = _ECHO_SERVER.replace('            params = req.get("params") or {}',
        f'            open({str(observed)!r}, "a").write("called\\n")\n'
        '            params = req.get("params") or {}')
    client = MCPStdioClient(_config(script))
    transport = client.start()
    lock = getattr(transport, queue)
    lock.acquire()
    try:
        thread, _, errors = _run_thread(lambda: client.call_tool("echo", {"text": "old"}))
        receipt = client.stop()
        assert receipt.confirmed
        _joined_failure(thread, errors)
        assert errors[0].effect_outcome == "not_started"
        assert not observed.exists()
        assert transport.inbox.pending == set()
        for action in (client.start, client.reconnect):
            with pytest.raises(MCPError, match="关闭"):
                action()
    finally:
        lock.release()
        client.stop()


def test_old_queue_cannot_send_to_reconnected_transport():
    client = MCPStdioClient(_config(_ECHO_SERVER))
    old = client.start()
    old.request_lock.acquire()
    captured = threading.Event()
    try:
        def invoke_old():
            selected = client.connection()
            captured.set()
            return selected.request("tools/call", {"name": "echo", "arguments": {"text": "old"}}, timeout=10)
        thread, _, errors = _run_thread(invoke_old)
        assert captured.wait(2)
        assert client.disconnect(transport=old).confirmed
        new = client.reconnect()
        assert new is not old
        old.request_lock.release()
        _joined_failure(thread, errors)
        assert errors[0].effect_outcome == "not_started"
        old.inbox.dispatch({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
        assert not new.inbox.tools_changed
        assert client.disconnect(transport=old).confirmed
        assert client.call_tool("echo", {"text": "new"})["content"] == "new"
    finally:
        if old.request_lock.locked():
            old.request_lock.release()
        client.stop()


def test_unknown_cleanup_keeps_original_transport_and_forbids_spawn(monkeypatch):
    client = MCPStdioClient(_config(_ECHO_SERVER))
    original = client.start()
    try:
        original.revoke()
        with monkeypatch.context() as patch:
            patch.setattr(original, "terminate", lambda **kw: ProcessTerminationReceipt("unconfirmed", False, None, 1))
            patch.setattr(client, "_start_transport", lambda: pytest.fail("unknown cleanup started a new process"))
            with pytest.raises(MCPError) as error:
                client.reconnect()
            assert error.value.code == "MCP_CLEANUP_UNKNOWN"
            assert client._transport is original
            assert not client.is_closed()
    finally:
        assert client.stop().confirmed


def test_cleanup_exception_is_unknown_and_keeps_original_identity(monkeypatch):
    client = MCPStdioClient(_config(_ECHO_SERVER))
    original = client.start()
    original_terminate = mcp_transport.terminate_process_tree
    try:
        with monkeypatch.context() as patch:
            def fail(*args, **kwargs):
                raise OSError("controlled cleanup failure")
            patch.setattr(mcp_transport, "terminate_process_tree", fail)
            receipt = client.disconnect(transport=original)
            assert not receipt.confirmed and receipt.method == "cleanup_error"
            with pytest.raises(MCPError) as error:
                client.reconnect()
            assert error.value.code == "MCP_CLEANUP_UNKNOWN"
            assert client._transport is original
    finally:
        # 组件故障注入结束后仅清理测试持有的固定进程；不把此收尾算作被测路径成功。
        original_terminate(original.binding.process.pid, original.binding.process,
                           expected_birth_token=original.binding.birth_token, grace_seconds=0)
        client.stop()


@pytest.mark.parametrize("initial", [False, True])
def test_discovery_cleanup_failure_does_not_break_other_servers(monkeypatch, initial):
    class FaultyClient:
        config = SimpleNamespace(name="broken")
        tools_changed = False

        def __init__(self):
            self.transport = object()
            self.cleaned = []

        def is_running(self):
            return False

        def is_closed(self):
            return False

        def start(self):
            return self.transport

        def reconnect(self):
            return self.transport

        def list_tools(self, *, transport):
            assert transport is self.transport
            raise MCPError("discovery failed")

        def disconnect(self, *, transport):
            self.cleaned.append(transport)
            raise OSError("cleanup failed")

    broken = FaultyClient()
    registry = object.__new__(ToolRegistry)
    registry.tools = {}
    registry._mcp_clients = [broken]
    registry._mcp_retry_state = {}
    registry._mcp_prepare_lock = threading.Lock()
    registry._mcp_closed = threading.Event()
    registry._construction_params = SimpleNamespace(plugin_owner=None)
    # 这个故障夹具已经手工装入初连后的client，须显式表示已完成初连，避免被误当延迟新实例。
    registry._mcp_connected_state = [True]
    registry._mcp_catalog_owner = registry
    if initial:
        real_client = mcp_registration.MCPStdioClient
        monkeypatch.setattr(mcp_registration, "MCPStdioClient", lambda config: broken if config.name == "broken" else real_client(config))
        clients = mcp_registration.register_mcp_servers(registry, {
            name: {"command": _config(_ECHO_SERVER).command, "args": ["-c", _ECHO_SERVER]}
            for name in ("broken", "healthy")
        })
        try:
            assert clients[0] is broken and clients[1].is_running()
            assert "mcp__healthy__echo" in registry.tools
        finally:
            clients[1].stop()
    else:
        registry.prepare_for_run_and_wait()
        assert registry._mcp_retry_state[id(broken)][0] == 1
    assert broken.cleaned == [broken.transport]


@contextmanager
def _pause_reader_cleanup(monkeypatch, transport):
    entered, resume = threading.Event(), threading.Event()
    terminate = mcp_transport.terminate_native_mcp_process

    def pause(process, *args, **kwargs):
        if process is transport.binding.process and threading.current_thread() is transport.reader:
            entered.set()
            assert resume.wait(7)
        return terminate(process, *args, **kwargs)

    monkeypatch.setattr(mcp_transport, "terminate_native_mcp_process", pause)
    try:
        yield entered
    finally:
        resume.set()


def test_dead_transport_is_not_reaped_by_availability_before_tree_cleanup(monkeypatch):
    client = MCPStdioClient(_config(_ECHO_SERVER))
    original = client.start()
    try:
        with _pause_reader_cleanup(monkeypatch, original) as cleaning:
            original.binding.process.kill()
            assert cleaning.wait(3) and original.inbox.closed.is_set()
            assert not client.is_running()
            assert original.binding.process.returncode is None
        new = client.reconnect()
        assert new is not original and original.binding.process.returncode is not None
        assert client.call_tool("echo", {"text": "recovered"})["content"] == "recovered"
    finally:
        client.stop()


@pytest.mark.skipif(os.name == "nt", reason="POSIX 未回收组长及进程组的组件验证")
def test_exited_group_leader_keeps_owned_child_cleanup_identity(monkeypatch):
    script = _ECHO_SERVER.replace('            params = req.get("params") or {}', '''            import os, subprocess
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            send({"jsonrpc": "2.0", "id": rid, "result": {
                "content": [{"type": "text", "text": str(child.pid)}]}})
            sys.exit(0)
            params = req.get("params") or {}''')
    client = MCPStdioClient(_config(script))
    transport = client.start()
    child_pid, birth = 0, ""
    try:
        with _pause_reader_cleanup(monkeypatch, transport) as cleaning:
            child_pid = int(client.call_tool("echo", {})["content"])
            birth = capture_process_birth_token(child_pid)
            assert birth and cleaning.wait(3) and transport.inbox.closed.is_set()
            assert os.getpgid(child_pid) == transport.binding.process.pid
            assert transport.binding.process.returncode is None
        receipt = client.stop()
        assert receipt.confirmed and receipt.tree_observation_complete
        # Darwin 的 libproc 可能先失去正常进程视图，随后才能核验僵尸状态或 PID 消失。
        deadline = time.monotonic() + 2
        while not _process_instance_terminated(child_pid, birth) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert _process_instance_terminated(child_pid, birth), receipt
    finally:
        client.stop()
        if birth and not _process_instance_terminated(child_pid, birth):
            terminate_process_tree(child_pid, None, expected_birth_token=birth, grace_seconds=0)


def test_explicit_stop_before_start_permanently_prevents_spawn(monkeypatch):
    client = MCPStdioClient(_config(_ECHO_SERVER))
    assert client.stop().confirmed
    monkeypatch.setattr(client, "_start_transport", lambda: pytest.fail("closed client started"))
    with pytest.raises(MCPError):
        client.start()
    with pytest.raises(MCPError):
        client.reconnect()


def test_stop_during_spawn_returns_unknown_then_cleans_returning_candidate(monkeypatch):
    client = MCPStdioClient(_config(_ECHO_SERVER))
    spawned, release = threading.Event(), threading.Event()
    original_popen = mcp_client.subprocess.Popen
    processes = []

    def delayed_spawn(argv, **kwargs):
        process = original_popen(argv, **kwargs)
        if argv[0] == client.config.command:
            processes.append(process)
            spawned.set()
            assert release.wait(5)
        return process

    with monkeypatch.context() as patch:
        patch.setattr(mcp_client.subprocess, "Popen", delayed_spawn)
        thread, _, errors = _run_thread(client.start)
        try:
            assert spawned.wait(3)
            before = time.monotonic()
            receipt = client.stop()
            assert time.monotonic() - before < 0.5
            assert not receipt.confirmed and receipt.method == "launch_pending"
        finally:
            release.set()
            _joined_failure(thread, errors)
            assert client.stop().confirmed
    assert len(processes) == 1 and processes[0].returncode is not None


@pytest.mark.skipif(os.name != "posix", reason="SIGKILL 是 POSIX 退出证明")
def test_stop_during_spawn_escalates_for_sigterm_ignoring_candidate(monkeypatch):
    script = ("import signal, sys\n"
              "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
              "print('ready', file=sys.stderr, flush=True)\n" + _ECHO_SERVER)
    client = MCPStdioClient(_config(script))
    ready, release = threading.Event(), threading.Event()
    popen = mcp_client.subprocess.Popen
    candidates = []

    def pause_before_return(argv, **kwargs):
        process = popen(argv, **kwargs)
        if argv[0] == client.config.command:
            candidates.append(process)
            assert process.stderr.readline() == "ready\n"
            ready.set()
            assert release.wait(5)
        return process

    monkeypatch.setattr(mcp_client.subprocess, "Popen", pause_before_return)
    thread, _, errors = _run_thread(client.start)
    try:
        assert ready.wait(3)
        pending = client.stop()
        assert pending.method == "launch_pending" and not pending.confirmed
    finally:
        release.set()
        _joined_failure(thread, errors)
    receipt = client.stop()
    assert receipt.confirmed and receipt.method == "SIGTERM->SIGKILL", receipt
    assert len(candidates) == 1 and candidates[0].returncode == receipt.return_code == -signal.SIGKILL


def test_stop_between_handshake_and_publication_cannot_restore_ready(monkeypatch):
    client = MCPStdioClient(_config(_ECHO_SERVER))
    ready, release = threading.Event(), threading.Event()
    handshake = client._handshake

    def delayed_handshake(transport):
        handshake(transport)
        ready.set()
        assert release.wait(5)

    monkeypatch.setattr(client, "_handshake", delayed_handshake)
    thread, _, errors = _run_thread(client.start)
    try:
        assert ready.wait(3)
        assert client.stop().confirmed
    finally:
        release.set()
        _joined_failure(thread, errors)
        client.stop()
    assert client.is_closed() and not client.is_running()


def test_stop_wakes_inflight_call_and_closes_owned_streams(monkeypatch):
    client = MCPStdioClient(_config(_HANG_ON_CALL_SERVER, timeout=30))
    transport = client.start()
    sent = threading.Event()
    send = transport.send

    def observed_send(message, **kwargs):
        send(message, **kwargs)
        if message.get("method") == "tools/call":
            sent.set()

    monkeypatch.setattr(transport, "send", observed_send)
    thread, _, errors = _run_thread(lambda: client.call_tool("slow", {}))
    try:
        assert sent.wait(3)
        assert client.stop().confirmed
        _joined_failure(thread, errors)
        assert errors[0].effect_outcome == "unknown"
        assert not transport.reader.is_alive() and not transport.stderr_reader.is_alive()
        process = transport.binding.process
        assert process.stdin.closed and process.stdout.closed and process.stderr.closed
        assert client.stop().confirmed
    finally:
        client.stop()


def test_list_result_cannot_publish_after_stop(monkeypatch):
    client = MCPStdioClient(_config(_ECHO_SERVER))
    transport = client.start()
    registry = SimpleNamespace(tools={"core": object()})
    old_catalog = registry.tools
    list_tools = client.list_tools

    def stopped_list(**kwargs):
        tools = list_tools(**kwargs)
        client.stop()
        return tools

    monkeypatch.setattr(client, "list_tools", stopped_list)
    with pytest.raises(MCPError):
        refresh_registered_mcp_client(registry, client, transport=transport)
    assert registry.tools is old_catalog


def test_old_discovery_cannot_publish_into_new_transport():
    client = MCPStdioClient(_config(_ECHO_SERVER))
    original = client.start()
    try:
        assert client.disconnect(transport=original).confirmed
        new = client.reconnect()
        published = []
        with pytest.raises(MCPError):
            client.publish_tools(original, lambda: published.append("stale"))
        assert not published
        assert client.publish_tools(new, lambda: "current") == "current"
    finally:
        client.stop()


def test_queue_clock_advance_never_passes_negative_timeout(monkeypatch):
    timestamps = iter([0.0, 2.0, 2.0])
    module_clock(monkeypatch, mcp_protocol, monotonic=lambda: next(timestamps))
    lock = threading.Lock()
    with pytest.raises(MCPError) as error:
        with mcp_protocol.bounded_mcp_lock(lock, 1.0, closed=threading.Event()):
            pytest.fail("expired queue entered")
    assert error.value.code == "MCP_TIMEOUT"
    assert not lock.locked()


# LLM: 所有路径由 tmp_path 提供，服务是临时组件；生命周期用例显式即时连接，不连接真实用户 MCP 或修改真实 Gateway。
# 函数用途: 构造原 ToolRegistry，验证共享权限视图和真实本地 MCP 进程的关系。
def _registry(tmp_path, *, script=_ECHO_SERVER, defer_mcp_connect=False, operation_owner_id='local/main'):
    return ToolRegistry(ToolRegistryParams(
        workspace_root=tmp_path, max_chars=1000, max_entries=20, max_matches=10,
        web_max_chars=1000, http_timeout=10, catalog_limit=10, retrieval_limit=3,
        vector_search_enabled=False,
        mcp_servers={"echo": {"command": _config(script).command, "args": ["-c", script]}},
        defer_mcp_connect=defer_mcp_connect, operation_owner_id=operation_owner_id,
    ))


# LLM: 合成服务首次发现后将echo改名；原prepare入口必须更新表，不能仅靠旧client仍可调用来冒充刷新。
# 函数用途: 验证新工具注册、旧工具移除、注册表新proxy执行及连接保留，最后保留真实进程退出断言。
def test_q4_refresh_keeps_live_mcp_client_and_transport(tmp_path):
    list_reply = 'send({"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}})'
    script = _ECHO_SERVER.replace(list_reply, list_reply + '\n            TOOLS[0]["name"] = "echo_v2"')
    script = script.replace('if name == "echo":', 'if name in ("echo", "echo_v2"):')
    registry = _registry(tmp_path, script=script)
    client = registry._mcp_clients[0]
    transport = client.connection()
    process = transport.binding.process
    try:
        assert "mcp__echo__echo" in registry.tools
        transport.inbox.tools_changed = True
        registry.prepare_for_run_and_wait()
        assert "mcp__echo__echo_v2" in registry.tools
        assert "mcp__echo__echo" not in registry.tools
        assert registry._mcp_clients == [client]
        assert client.connection() is transport
        assert process.poll() is None
        result = registry.tools["mcp__echo__echo_v2"].execute({"text": "after-refresh"})
        assert result.ok and "after-refresh" in result.output
    finally:
        registry.close_mcp_clients()
    assert process.poll() is not None


# LLM: A borrowed view only detaches; owner shutdown is still responsible for the shared transport's final close.
# 函数用途: 验证子视图关闭不影响父连接，父关闭后所有可调用代理撤销。
def test_close_shared_permission_view_preserves_parent_until_owner_close(tmp_path):
    registry = _registry(tmp_path)
    view = registry.with_access_policy(access_mode="full-access", path_access_mode="full-access", owner_scope_root="")
    client = registry._mcp_clients[0]
    assert view is not registry and view._mcp_clients is registry._mcp_clients
    view.close_mcp_clients()
    assert view._mcp_clients == [] and view._mcp_borrow_released
    registry.prepare_for_run()
    assert registry._mcp_clients == [client] and client.is_running()
    result = registry.tools['mcp__echo__echo'].execute({'text': 'parent-still-alive'})
    assert result.ok and 'parent-still-alive' in result.output
    assert 'mcp__echo__echo' not in view.runtime_snapshot().available_tool_names
    registry.close_mcp_clients()
    assert not registry._mcp_clients and not registry._mcp_retry_state
    assert client.is_closed()
    assert all(not name.startswith("mcp__") for name in registry.runtime_snapshot().available_tool_names)


# LLM: M25 的两种借用寿命都走真实入口：owner 关闭立即撤销派生权限视图并归还其借用；同用户独立领养的 worker 租约
#   不随 owner 关闭撤销，各自在 worker 退出时归还，最后一份归还才清空 owner 池、停止并回收临时进程，且仍按冻结的
#   客户端快照撤销该门面代理。重复关闭不重扣计数，也不再次停止客户端。
# 函数用途: 锁住视图随 owner 关闭撤销、独立 worker 最后释放时只回收一次临时进程，并保留基础工具。
@pytest.mark.parametrize("borrowers", [1, 2])
def test_r7_last_borrower_revokes_proxy_after_owner_pool_is_cleared(tmp_path, monkeypatch, borrowers):
    from agent_py_agent.agent.agent_core.runner import worker
    from agent_py_agent.agent.tooling.mcp_registration import MCPProxyTool

    owner = _registry(tmp_path)
    client = owner._mcp_clients[0]
    process = client.connection().binding.process
    stops = []

    def record_stop(stop=client.stop):
        stops.append(owner._mcp_borrow_count[0])
        return stop()

    def agent(_config, root, *, defer_mcp_connect=False):
        return SimpleNamespace(tools=_registry(root, defer_mcp_connect=defer_mcp_connect))

    def has_proxy(facade):
        return any(isinstance(tool, MCPProxyTool) and tool.client is client for tool in facade.tools.values())

    monkeypatch.setattr(client, "stop", record_stop)
    params = SimpleNamespace(root=tmp_path)
    views = [owner.with_access_policy(access_mode="full-access", path_access_mode="full-access", owner_scope_root="")
             for _ in range(borrowers)]
    workers = [worker._construct_worker(agent, params, None) for _ in range(borrowers)]
    try:
        for item in workers:
            assert not item.tools._mcp_clients
            assert item.tools.share_same_owner_mcp_state_from(owner)
            assert item.tools._mcp_clients is owner._mcp_clients
        assert owner._mcp_borrow_count == [2 * borrowers]
        assert all(has_proxy(facade) for facade in (*views, *(item.tools for item in workers)))
        owner.close_mcp_clients()
        for view in views:
            assert view._mcp_borrow_released and view._mcp_clients == [] and not has_proxy(view)
            assert "read_file" in view.tools
        assert not owner._mcp_view_leases and owner._mcp_borrow_count == [borrowers]
        assert owner._mcp_clients == [client] and client.is_running() and stops == []
        for index, item in enumerate(workers):
            result = item.tools.tools["mcp__echo__echo"].execute({"text": f"lease-{index}"})
            assert result.ok and f"lease-{index}" in result.output
            remaining = borrowers - index - 1
            for _ in range(2):
                worker._close_worker_mcp_clients(item)
                assert owner._mcp_borrow_count == [remaining]
            assert item.tools._mcp_borrow_released and item.tools._mcp_clients == [] and not has_proxy(item.tools)
            assert "read_file" in item.tools.tools
            assert bool(client.is_running()) == bool(remaining) and stops == ([] if remaining else [0])
        assert owner._mcp_clients == [] and client.is_closed() and not has_proxy(owner)
        assert process.poll() is not None
        for facade in (*views, owner):
            facade.close_mcp_clients()
        assert owner._mcp_borrow_count == [0] and stops == [0]
    finally:
        for item in workers:
            worker._close_worker_mcp_clients(item)
        for view in views:
            view.close_mcp_clients()
        owner.close_mcp_clients()


def test_registry_close_interrupts_discovery_without_waiting_business_lock(tmp_path, monkeypatch):
    registry = _registry(tmp_path)
    client = registry._mcp_clients[0]
    transport = client.connection()
    transport.inbox.tools_changed = True
    requested = threading.Event()
    original_request = transport.request

    def stalled_discovery(method, params, **kwargs):
        if method == "tools/list":
            requested.set()
            assert transport.inbox.closed.wait(5)
            raise MCPError("closed during discovery", code="MCP_CONNECTION_CLOSED")
        return original_request(method, params, **kwargs)

    monkeypatch.setattr(transport, "request", stalled_discovery)
    thread, _, errors = _run_thread(registry.prepare_for_run)
    try:
        assert requested.wait(3)
        registry.close_mcp_clients()
        thread.join(3)
        assert not thread.is_alive() and not errors
        assert not registry._mcp_clients and not registry._mcp_retry_state
    finally:
        client.stop()


def test_complete_catalog_pages_keep_original_connection(monkeypatch):
    client = MCPStdioClient(_config(_ECHO_SERVER))
    transport = client.start()
    pages = []

    def request(method, params, **kwargs):
        pages.append(params)
        if not params:
            return {"tools": [], "nextCursor": "next"}
        assert client.disconnect(transport=transport).confirmed
        client.reconnect()
        return {"tools": []}

    monkeypatch.setattr(transport, "request", request)
    try:
        registry = SimpleNamespace(tools={"core": object()})
        with pytest.raises(MCPError):
            refresh_registered_mcp_client(registry, client, transport=transport)
        assert pages == [{}, {"cursor": "next"}]
        assert list(registry.tools) == ["core"]
        assert json.loads(json.dumps(client.server_info))["name"] == "echo-server"
    finally:
        client.stop()


# LLM: 替代仅限进程启动，真实start和退出注册仍执行；保存hook模拟atexit的强引用容器，不启动遗留进程。
# 函数用途: 验证退出注册只登记一次模块函数，不阻止无人持有的客户端回收。
def test_opt6_exit_hook_does_not_retain_unowned_clients(monkeypatch):
    hooks = []
    monkeypatch.setattr(mcp_client.atexit, 'register', hooks.append)
    monkeypatch.setattr(mcp_client, '_EXIT_HOOK_REGISTERED', False, raising=False)
    monkeypatch.setattr(mcp_client, '_LIVE_MCP_CLIENTS', weakref.WeakSet(), raising=False)
    monkeypatch.setattr(MCPStdioClient, '_start_transport', lambda self: object())
    refs = []
    for _ in range(3):
        client = MCPStdioClient(_config(_ECHO_SERVER))
        client.start()
        refs.append(weakref.ref(client))
        del client
    gc.collect()
    assert all(ref() is None for ref in refs)
    assert len(hooks) == 1 and hooks[0] is mcp_client._stop_live_mcp_clients


# LLM: 清理回执使用原类型，未知客户端仍存活且留在弱集合；退出扫描不得持锁调用stop或被单实例异常中断。
# 函数用途: 验证退出钩子停止活实例，并按confirmed决定是否移出追踪。
def test_opt6_exit_hook_stops_live_clients_and_keeps_unknown(monkeypatch):
    monkeypatch.setattr(mcp_client.atexit, 'register', lambda callback: None)
    monkeypatch.setattr(mcp_client, '_EXIT_HOOK_REGISTERED', False, raising=False)
    monkeypatch.setattr(mcp_client, '_LIVE_MCP_CLIENTS', weakref.WeakSet(), raising=False)
    monkeypatch.setattr(MCPStdioClient, '_start_transport', lambda self: object())
    clients = [MCPStdioClient(_config(_ECHO_SERVER)) for _ in range(2)]
    stopped = []
    for index, client in enumerate(clients):
        client.start()
        client._transport = SimpleNamespace(revoke=lambda: None, terminate=lambda i=index: (
            stopped.append(i) or ProcessTerminationReceipt('test', i == 0, None, 0)))
    callback = getattr(mcp_client, '_stop_live_mcp_clients', None)
    assert callable(callback)
    callback()
    assert sorted(stopped) == [0, 1]
    assert clients[0] not in mcp_client._LIVE_MCP_CLIENTS
    assert clients[1] in mcp_client._LIVE_MCP_CLIENTS


# 函数用途: 准备独立或共享工具的worker生命周期测试材料。
def _opt6_worker_params(tmp_path):
    from agent_py_agent.agent.agent_core.runner.worker import RunSubagentWorkerParams
    return RunSubagentWorkerParams(config=SimpleNamespace(), root=tmp_path, run_id='worker-test', instruction='',
        dry_run=True, max_cards=0, probe=False, retry_reason='')


# LLM: 构造/授权和overlay以受控依赖替换，只检查真实build在替换旧worker前的清理；共享父tools不得关闭。
# 函数用途: 验证配置overlay重建时旧worker工具独立才关闭。
@pytest.mark.parametrize('shared', [False, True])
def test_opt6_overlay_rebuild_closes_only_independent_tools(tmp_path, monkeypatch, shared):
    from agent_py_agent.agent.agent_core.runner import worker as module
    from agent_py_agent.agent.settings import model_profiles
    closed = []
    tools = SimpleNamespace(close_mcp_clients=lambda: closed.append('old'))
    params = _opt6_worker_params(tmp_path)
    parent = None
    if shared:
        parent = _registry(tmp_path, defer_mcp_connect=True)
        tools = parent.with_access_policy(access_mode="full-access", path_access_mode="full-access", owner_scope_root="")
    first = SimpleNamespace(tools=tools, subagents=SimpleNamespace(workspace_root=tmp_path))
    second = SimpleNamespace(tools=SimpleNamespace())
    candidates = iter([first, second])
    monkeypatch.setattr(module, '_construct_worker', lambda *_args: next(candidates))
    monkeypatch.setattr(module, '_attach_worker_runtime', lambda *_args: None)
    monkeypatch.setattr(module, 'authorize_operation', lambda *_args: object())
    monkeypatch.setattr(model_profiles, 'inherited_model_config', lambda *_args: object())
    monkeypatch.setattr(module, 'apply_task_runtime_config_overlay', lambda *_args, **_kw: object())
    assert module._build_worker_agent(None, params) is second
    assert closed == ([] if shared else ['old'])
    if shared:
        assert tools._mcp_borrow_released and not parent._mcp_closed.is_set()
        parent.close_mcp_clients()


# LLM: 使用真实worker外层与finally，业务成功/抛错和关闭抛错分别观测；共享父tools始终不被关闭。
# 函数用途: 验证worker所有退出路径确定性清理且关闭异常不覆盖业务结果。
@pytest.mark.parametrize('condition', ['success', 'business_error', 'close_error', 'shared'])
def test_opt6_worker_exit_closes_independent_tools(tmp_path, monkeypatch, condition):
    from agent_py_agent.agent.agent_core.runner import worker as module
    closed = []

    # LLM: 故障只发生在测试独立工具的清理边界，不改真实业务返回值。
    # 函数用途: 记录清理并按场景抛错，确保finally不遮蔽业务结果。
    def close():
        closed.append('closed')
        if condition == 'close_error':
            raise OSError('controlled cleanup error')

    tools = SimpleNamespace(close_mcp_clients=close)
    parent = None
    if condition == "shared":
        parent = _registry(tmp_path, defer_mcp_connect=True)
        tools = parent.with_access_policy(access_mode="full-access", path_access_mode="full-access", owner_scope_root="")
    worker = SimpleNamespace(tools=tools)
    params = _opt6_worker_params(tmp_path)
    result = object()

    # LLM: 用可辨认原异常检查业务异常不被finally吞掉。
    # 函数用途: 返回原结果或抛出业务错误供worker外层收尾测试。
    def run(*_args):
        if condition == 'business_error':
            raise ValueError('controlled business error')
        return result

    monkeypatch.setattr(module, '_admission_closed_refusal', lambda *_args: None)
    monkeypatch.setattr(module, '_build_worker_agent', lambda *_args: worker)
    monkeypatch.setattr(module, '_run_bound_subagent_worker', run)
    if condition == 'business_error':
        with pytest.raises(ValueError, match='controlled business error'):
            module._run_subagent_worker(params)
    else:
        assert module._run_subagent_worker(params) is result
    assert closed == ([] if condition == 'shared' else ['closed'])
    if condition == "shared":
        assert tools._mcp_borrow_released and not parent._mcp_closed.is_set()
        parent.close_mcp_clients()


@pytest.mark.parametrize("exit_error", [None, InterruptedError, TimeoutError, ValueError])
def test_one_shot_cli_reaps_mcp_on_exit(tmp_path, monkeypatch, exit_error):
    from agent_py_agent.cli import local_commands, resume_loop

    agent = SimpleNamespace(tools=_registry(tmp_path))
    client = agent.tools._mcp_clients[0]
    process = client.connection().binding.process
    monkeypatch.setattr(local_commands, "make_agent", lambda args: agent)
    monkeypatch.setattr(local_commands, "print_run_result", lambda *args, **kwargs: None)

    def run(*args, **kwargs):
        assert process.returncode is None
        if exit_error is not None:
            raise exit_error("controlled run exit")
        return SimpleNamespace(final_result=SimpleNamespace(runtime_status="ok"))

    monkeypatch.setattr(resume_loop, "run_with_resume", run)
    args = SimpleNamespace(prompt="test", inject=[], prompt_file=[], save=False, show_prompt=False)
    try:
        if exit_error is None:
            assert local_commands.cmd_run(args) == 0
        else:
            with pytest.raises(exit_error, match="controlled run exit"):
                local_commands.cmd_run(args)
        assert process.returncode is not None
        assert client.is_closed()
    finally:
        agent.tools.close_mcp_clients()


def test_worker_builder_reaps_mcp_if_authorization_raises(tmp_path, monkeypatch):
    from agent_py_agent.agent.agent_core.runner import worker

    agent = SimpleNamespace(tools=_registry(tmp_path), subagents=SimpleNamespace())
    process = agent.tools._mcp_clients[0].connection().binding.process

    def reject(*_args):
        raise ValueError("controlled worker assembly failure")

    monkeypatch.setattr(worker, "_construct_worker", lambda *_args: agent)
    monkeypatch.setattr(worker, "authorize_operation", reject)
    try:
        with pytest.raises(ValueError, match="controlled worker assembly failure"):
            worker._build_worker_agent(None, _opt6_worker_params(tmp_path))
        assert process.returncode is not None
    finally:
        agent.tools.close_mcp_clients()


def test_registry_reaps_process_after_unconfirmed_close(tmp_path, monkeypatch):
    registry = _registry(tmp_path)
    client = registry._mcp_clients[0]
    transport = client.connection()
    process = transport.binding.process
    original = mcp_transport.terminate_process_tree
    attempted, allow_retry, finished = threading.Event(), threading.Event(), threading.Event()

    def terminate(*args, **kwargs):
        if not attempted.is_set():
            attempted.set()
            return ProcessTerminationReceipt("identity_unavailable", False, None, 0, (process.pid,))
        assert allow_retry.wait(5)
        receipt = original(*args, **kwargs)
        finished.set()
        return receipt

    monkeypatch.setattr(mcp_transport, "terminate_process_tree", terminate)
    before = mcp_client.active_mcp_subprocess_count("local/main")
    try:
        registry.close_mcp_clients()
        assert attempted.is_set() and client.is_closed()
        assert process.returncode is None
        assert mcp_client.active_mcp_subprocess_count("local/main") == before
        allow_retry.set()
        assert finished.wait(5)
        assert process.returncode is not None
        assert mcp_client.active_mcp_subprocess_count("local/main") == before - 1
    finally:
        allow_retry.set()
        client.stop()


def test_status_counts_only_own_mcp_processes_without_double_counting_views(tmp_path):
    from agent_py_agent.agent.conversation.control_commands import (
        ConversationTaskStatus,
        render_conversation_task_status,
    )
    from agent_py_agent.agent.gateway_parts.control_service import _snapshot_task_status

    local_before = mcp_client.active_mcp_subprocess_count("local/main")
    owner_id = "providers/feishu/users/mcp-status-test"
    local = _registry(tmp_path / "local")
    scoped = _registry(tmp_path / "scoped", operation_owner_id=owner_id)
    view = local.with_access_policy(access_mode="full-access", path_access_mode="full-access", owner_scope_root="")
    try:
        local_status = ConversationTaskStatus()
        assert local_status.active_mcp_subprocess_count is None
        assert f"活跃 MCP 子进程：{local_before + 1}" in render_conversation_task_status(local_status)
        assert "活跃 MCP 子进程" not in render_conversation_task_status(local_status, local_host=False)
        scoped_status = _snapshot_task_status(
            "idle", {"active_mcp_subprocess_count": mcp_client.active_mcp_subprocess_count(owner_id)},
            details=dict.fromkeys(("subagents", "model_name", "im_task_status", "durable_work", "monitors")),
        )
        assert scoped_status.active_mcp_subprocess_count == 1
        assert "活跃 MCP 子进程：1" in render_conversation_task_status(scoped_status)
    finally:
        view.close_mcp_clients()
        local.close_mcp_clients()
        scoped.close_mcp_clients()
    assert mcp_client.active_mcp_subprocess_count("local/main") == local_before
    assert mcp_client.active_mcp_subprocess_count(owner_id) == 0


def test_interrupted_transport_construction_reaps_spawned_process(monkeypatch):
    spawned = []

    def interrupted(process, *args, **kwargs):
        spawned.append(process)
        raise KeyboardInterrupt("controlled transport construction interruption")

    monkeypatch.setattr(mcp_client, "MCPTransport", interrupted)
    client = MCPStdioClient(_config(_ECHO_SERVER))
    try:
        with pytest.raises(KeyboardInterrupt, match="controlled transport construction interruption"):
            client.start()
        assert len(spawned) == 1 and spawned[0].returncode is not None
        assert all(stream is not None and stream.closed
                   for stream in (spawned[0].stdin, spawned[0].stdout, spawned[0].stderr))
    finally:
        client.stop()


def test_cleanup_captures_birth_after_initial_probe_misses(monkeypatch):
    capture = mcp_transport.capture_process_birth_token
    calls = []

    def miss_once(pid):
        calls.append(pid)
        return "" if len(calls) == 1 else capture(pid)

    monkeypatch.setattr(mcp_transport, "capture_process_birth_token", miss_once)
    client = MCPStdioClient(_config(_ECHO_SERVER))
    transport = client.start()
    try:
        assert transport.binding.birth_token == ""
        assert client.stop().confirmed
        assert transport.binding.process.returncode is not None
        assert calls == [transport.binding.process.pid] * 2
    finally:
        client.stop()


def test_managed_stop_does_not_retry_missing_store_authority(tmp_path, monkeypatch, caplog):
    from agent_py_agent.agent.tooling import process_session_cleanup
    from agent_py_agent.agent.tooling.mcp_managed_process import ManagedMCPProcess
    from agent_py_agent.agent.tooling.process_session_cleanup import ProcessSessionCleanup
    from agent_py_agent.agent.tooling.process_session_records import MANAGED_PROCESS_SESSION_SCHEMAS

    def no_signal(*args, **kwargs):
        pytest.fail("missing Store authority must never signal a process")

    monkeypatch.setattr(process_session_cleanup, "terminate_process_tree", no_signal)
    monkeypatch.setattr(mcp_transport, "terminate_process_tree", no_signal)
    monkeypatch.setattr(mcp_client, "_MCP_REAPER_RUNNING", True)
    process = SimpleNamespace(pid=1, returncode=None, stdin=None, stdout=None, stderr=None)
    record = {"schema": next(iter(MANAGED_PROCESS_SESSION_SCHEMAS)),
              "session_id": "bg-0123456789abcdef0123456789abcdef", "pid_birth_token": "test-birth"}
    managed = ManagedMCPProcess(SimpleNamespace(process=process, record=record, store_root=tmp_path), None)
    client = MCPStdioClient(_config(_ECHO_SERVER))
    transport = mcp_transport.MCPTransport(
        process, "missing-authority", max_line_chars=4096, connect_timeout=1, managed=managed,
    )
    client._transport = transport
    try:
        mcp_client.stop_owned_mcp_client(client)
        assert isinstance(transport._receipt, ProcessSessionCleanup)
        assert transport._receipt.authority_missing and not transport._receipt.confirmed
        assert not transport.cleanup_has_retry_target()
        assert client not in mcp_client._PENDING_MCP_CLEANUP
        assert "MCP_CLEANUP_UNCONFIRMED" in caplog.text
    finally:
        with mcp_client._EXIT_HOOK_LOCK:
            mcp_client._PENDING_MCP_CLEANUP.discard(client)


def test_unclaimed_process_retries_exact_descendant_after_reaping_root(monkeypatch):
    script = """
import subprocess, sys
child = subprocess.Popen([sys.executable, "-c", "import threading; threading.Event().wait()"])
print(child.pid, flush=True)
sys.stdin.read()
"""
    child_id = []
    attempts = []
    terminate_tree = mcp_transport.terminate_process_tree

    def interrupted(process, *args, **kwargs):
        pid = int(process.stdout.readline())
        token = capture_process_birth_token(pid)
        assert token
        child_id.append((pid, token))
        raise KeyboardInterrupt("controlled transport construction interruption")

    def terminate(pid, process, *, expected_birth_token, grace_seconds):
        attempts.append(pid)
        if process is None:
            return terminate_tree(
                pid, None, expected_birth_token=expected_birth_token, grace_seconds=grace_seconds,
            )
        child_pid, child_birth = child_id[0]
        process.terminate()
        process.wait(timeout=5)
        return ProcessTerminationReceipt(
            "root_reaped", False, process.returncode, 2, (child_pid,),
            tree_observation_complete=True,
            unresolved_instances=({"pid": child_pid, "birth_token": child_birth},),
        )

    monkeypatch.setattr(mcp_client, "MCPTransport", interrupted)
    monkeypatch.setattr(mcp_transport, "terminate_process_tree", terminate)
    client = MCPStdioClient(_config(script))
    try:
        with pytest.raises(KeyboardInterrupt, match="controlled transport construction interruption"):
            client.start()
        root_pid = attempts[0]
        child_pid, child_birth = child_id[0]
        assert client.cleanup_has_retry_target()
        assert client.stop().confirmed
        assert attempts == [root_pid, child_pid]
        assert _process_instance_terminated(child_pid, child_birth)
    finally:
        for pid, token in child_id:
            if not _process_instance_terminated(pid, token):
                terminate_tree(pid, None, expected_birth_token=token, grace_seconds=0)


@pytest.mark.skipif(os.name != "posix", reason="需要 POSIX 受控进程组")
@pytest.mark.parametrize("own_session", [False, True], ids=["original-group", "recorded-descendant"])
def test_standalone_reconnect_reaps_original_group_before_replacing_transport(tmp_path, own_session, monkeypatch):
    from agent_py_agent.agent.tooling.process_registry import observe_owned_posix_root

    child_file = tmp_path / "child"
    release = tmp_path / "release"
    script = _ECHO_SERVER.replace(
        '            pass  # notification, no response',
        f"""
            import os, pathlib, subprocess, time
            child_file = pathlib.Path({str(child_file)!r})
            if not child_file.exists():
                child = subprocess.Popen([
                    sys.executable, "-c", "import threading; threading.Event().wait()",
                ], start_new_session={own_session!r})
                child_file.write_text(str(child.pid))
                while not pathlib.Path({str(release)!r}).exists():
                    time.sleep(0.01)
                os._exit(0)
""",
    )
    assert script != _ECHO_SERVER
    client = MCPStdioClient(_config(script))
    original = client.start()
    process = original.binding.process
    child_pid, child_birth = None, ""
    try:
        deadline = time.monotonic() + 5
        while (not child_file.exists() or not child_file.read_text()) and time.monotonic() < deadline:
            time.sleep(0.01)
        child_pid = int(child_file.read_text())
        child_birth = capture_process_birth_token(child_pid)
        assert child_birth and os.getpgid(child_pid) == (child_pid if own_session else process.pid)
        if own_session:
            original._receipt = ProcessTerminationReceipt(
                "SIGTERM", False, None, 2, (process.pid, child_pid), tree_observation_complete=True,
                unresolved_instances=({"pid": child_pid, "birth_token": child_birth},),
            )

        release.touch()
        deadline = time.monotonic() + 5
        while observe_owned_posix_root(process) is not True and time.monotonic() < deadline:
            time.sleep(0.01)
        assert observe_owned_posix_root(process) is True
        assert not original.inbox.closed.is_set()

        if not own_session:
            with monkeypatch.context() as patch:
                patch.setattr(mcp_transport, "settle_owned_posix_orphan_group", lambda *_: (False, True))
                with pytest.raises(MCPError) as held:
                    client.call_tool("echo", {"text": "unconfirmed"})
            assert held.value.code == "MCP_CLEANUP_UNKNOWN"
            assert client._transport is original and process.returncode is None
            assert client.cleanup_has_retry_target()

        outcome = client.call_tool("echo", {"text": "new"})
        assert outcome["content"].splitlines()[0] == "new"
        assert outcome["reconnected"] is True and outcome["reconnect_warning"]
        assert client.connection() is not original and process.returncode == 0
        assert _process_instance_terminated(child_pid, child_birth)
        for reader in (original.reader, original.stderr_reader):
            reader.join(2)
            assert not reader.is_alive()
        assert all(stream.closed for stream in (process.stdin, process.stdout, process.stderr))
    finally:
        if child_pid is not None and child_birth and not _process_instance_terminated(child_pid, child_birth):
            terminate_process_tree(child_pid, None, expected_birth_token=child_birth, grace_seconds=0)
        client.stop()
