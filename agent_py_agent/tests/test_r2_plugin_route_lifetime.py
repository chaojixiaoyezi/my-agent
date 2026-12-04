"""用私有 TCP broker 和无网络行为的测试子进程验证插件租约合同。"""

import errno
import os
import signal
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import plugin_runtime
from agent_py_agent.agent.attempt import egress_broker
from agent_py_agent.agent.attempt.sandbox import AttemptSandboxSpec
from agent_py_agent.agent.tooling import mcp_transport
from agent_py_agent.agent.tooling.background_process_launch import BackgroundLaunchError
from agent_py_agent.agent.tooling.mcp_client import MCPError, MCPStdioClient
from agent_py_agent.agent.tooling.mcp_managed_process import ManagedMCPProcess
from agent_py_agent.agent.tooling.process_registry import ProcessTerminationReceipt
from agent_py_agent.tests.slo.load import wait_until
from agent_py_agent.tests.test_mcp_client import _config

# 子进程只读写测试 JSON-RPC 管道，不接触网络。
_MCP_CHILD = """
import json
import sys
for line in sys.stdin:
    message = json.loads(line)
    if message["method"] == "initialize":
        result = {"protocolVersion": message["params"]["protocolVersion"],
                  "capabilities": {}, "serverInfo": {}}
        print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)
"""


@pytest.fixture
def harness(tmp_path, monkeypatch):
    owner = SimpleNamespace(owner_id="local/main", root=tmp_path, home_dir=tmp_path,
                            plugins_dir=tmp_path / "plugins")
    cwd = owner.plugins_dir / "environments" / "fixture"
    cwd.mkdir(parents=True)
    manifest = SimpleNamespace(plugin_id="fixture", permissions=object(), has_mcp_runtime=True,
                               host_api=(), host_api_v9=False, tools=(), settings_schema={})
    activation = SimpleNamespace(phase="active", activation_id="fixture",
                                 plan=SimpleNamespace(environment_ref="fixture", interpreter_fingerprint="fixture"))
    installation = SimpleNamespace(manifest=manifest, activation=activation, settings_json="{}")
    reference = SimpleNamespace(available=lambda: True, require=lambda **kw: installation, owner=lambda: owner)
    sandbox = AttemptSandboxSpec(tmp_path, tmp_path, tmp_path, tmp_path)
    broker = egress_broker.EgressBroker(gateway_endpoint=lambda: ((), "fixture"))
    policy = egress_broker.NetworkEgressPolicy("public_only")
    state = SimpleNamespace(broker=broker, policy=policy, leases=[], processes=[], confirmed=True, fail_launch=False,
                            fail_compile=False, fail_handshake=False, child=None)

    plan_egress = egress_broker.plan_sandbox_egress

    def plan(record, *, network_access):
        result = plan_egress(record, network_access=network_access, platform_name="Darwin", broker=broker)
        state.leases.append(result.lease)
        return result

    def compile_argv(argv, spec):
        if state.fail_compile and spec.egress_route is not None:
            raise ValueError("fixture compiler rejection")
        return argv

    def launch(_activation, *, argv, cwd, environment, timeout):
        if state.fail_launch:
            raise OSError("fixture launch rejection")
        if state.fail_handshake:
            argv = [sys.executable, "-c", "pass"]
        child = state.child
        if child is not None:
            argv, fds = child
        else:
            fds = ()
        process = subprocess.Popen(argv, cwd=cwd, env=environment, stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, pass_fds=fds)
        state.processes.append(process)

        def terminate():
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
            return ProcessTerminationReceipt("fixture", state.confirmed, process.returncode, 1)

        return SimpleNamespace(hosted=SimpleNamespace(process=process, record={"pid_birth_token": "fixture"}),
                               terminate=terminate, transaction=lambda check: nullcontext(),
                               require=lambda transaction, **kwargs: reference.require(**kwargs))

    monkeypatch.setattr(plugin_runtime.PluginActivationRef, "from_owner", lambda *a, **kw: reference)
    monkeypatch.setattr(plugin_runtime, "_launch_argv", lambda *a: (sys.executable, ["-c", _MCP_CHILD], cwd))
    monkeypatch.setattr(plugin_runtime, "_plugin_v8_sandbox", lambda *a: None)
    monkeypatch.setattr(plugin_runtime, "plugin_sandbox_spec", lambda **kw: sandbox)
    monkeypatch.setattr(plugin_runtime, "plugin_owner_egress_record", lambda *a, **kw: policy.to_record())
    monkeypatch.setattr(plugin_runtime, "sandboxed_plugin_argv", compile_argv)
    monkeypatch.setattr(egress_broker, "plan_sandbox_egress", plan)
    monkeypatch.setattr(ManagedMCPProcess, "launch", launch)
    client = plugin_runtime.PluginMCPClient(owner, installation)
    state.client = client
    try:
        yield state
    finally:
        try:
            if not client.is_closed():
                client.stop()
        finally:
            for process in state.processes:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=5)
            broker.close()


def _assert_routes(harness, *, leases, listeners):
    harness.broker.reap_idle_routes()
    snapshot = harness.broker.snapshot()
    assert (snapshot["route_leases"], snapshot["routes_alive"]) == (leases, listeners)


def test_never_launched_facade_owns_no_lease(harness):
    _assert_routes(harness, leases=0, listeners=0)
    assert harness.leases == []
    assert harness.processes == []


def test_confirmed_idle_stop_retires_last_listener_and_lease(harness):
    harness.client.start()
    _assert_routes(harness, leases=1, listeners=1)
    assert harness.client.idle_stop_if_due(harness.client.last_used + 2, 1).confirmed
    _assert_routes(harness, leases=0, listeners=0)


@pytest.mark.parametrize("failure", ["launch", "compile", "handshake"])
def test_failed_start_returns_lease_and_allows_retry(harness, failure):
    setattr(harness, f"fail_{failure}", True)
    with pytest.raises(ValueError if failure == "compile" else MCPError):
        harness.client.start()
    _assert_routes(harness, leases=0, listeners=0)
    setattr(harness, f"fail_{failure}", False)
    assert harness.client.reconnect().is_running()
    _assert_routes(harness, leases=1, listeners=1)


def test_cleanup_unknown_retains_original_lease_until_confirmed(harness):
    first = harness.client.start()
    harness.confirmed = False
    assert not harness.client.disconnect(transport=first).confirmed
    _assert_routes(harness, leases=1, listeners=1)
    with pytest.raises(MCPError, match="清理尚未确认"):
        harness.client.reconnect()
    assert len(harness.processes) == 1
    harness.confirmed = True
    assert harness.client.disconnect(transport=first).confirmed
    _assert_routes(harness, leases=0, listeners=0)


def test_unknown_failed_handshake_retains_lease_until_permanent_stop(harness):
    harness.confirmed, harness.fail_handshake = False, True
    with pytest.raises(MCPError):
        harness.client.start()
    _assert_routes(harness, leases=1, listeners=1)
    assert not harness.client.stop().confirmed
    _assert_routes(harness, leases=0, listeners=0)


def test_late_close_receipt_cannot_release_replacement_lease(harness, monkeypatch):
    first = harness.client.start()
    terminate_first = first.terminate
    confirmed, finish = threading.Event(), threading.Event()

    def delayed_terminate():
        receipt = terminate_first()
        if not confirmed.is_set():
            confirmed.set()
            assert finish.wait(timeout=5)
        return receipt

    monkeypatch.setattr(first, "terminate", delayed_terminate)
    with ThreadPoolExecutor(max_workers=1) as pool:
        late = pool.submit(harness.client.disconnect, transport=first)
        try:
            assert confirmed.wait(timeout=5)
            second = harness.client.reconnect()
            assert second is not first and second.is_running()
            assert len(harness.leases) == 2 and harness.leases[0] is not harness.leases[1]
            _assert_routes(harness, leases=1, listeners=1)
        finally:
            finish.set()
        assert late.result(timeout=5).confirmed
    _assert_routes(harness, leases=1, listeners=1)
    assert harness.client.disconnect(transport=second).confirmed
    _assert_routes(harness, leases=0, listeners=0)



def test_unconfirmed_launch_before_transport_publication_holds_lease(harness, monkeypatch):
    failure = BackgroundLaunchError(OSError("fixture launch cleanup unknown"), {}, False)

    def launch(*args, **kwargs):
        raise failure

    monkeypatch.setattr(ManagedMCPProcess, "launch", launch)
    with pytest.raises(BackgroundLaunchError) as result:
        harness.client.start()
    assert result.value is failure
    _assert_routes(harness, leases=1, listeners=1)
    with pytest.raises(BackgroundLaunchError):
        harness.client.reconnect()
    with pytest.raises(BackgroundLaunchError):
        harness.client.stop()
    assert len(harness.leases) == 1
    _assert_routes(harness, leases=0, listeners=0)



def test_permanent_close_while_compiling_cannot_publish_transport(harness, monkeypatch):
    compiler = plugin_runtime.sandboxed_plugin_argv
    compiling, finish = threading.Event(), threading.Event()

    def delayed_compiler(argv, spec):
        compiling.set()
        assert finish.wait(timeout=5)
        return compiler(argv, spec)

    monkeypatch.setattr(plugin_runtime, "sandboxed_plugin_argv", delayed_compiler)
    with ThreadPoolExecutor(max_workers=1) as pool:
        starting = pool.submit(harness.client.start)
        try:
            assert compiling.wait(timeout=5)
            _assert_routes(harness, leases=1, listeners=1)
            harness.client.stop()
        finally:
            finish.set()
        with pytest.raises(MCPError, match="永久关闭"):
            starting.result(timeout=5)
    assert not harness.processes
    _assert_routes(harness, leases=0, listeners=0)



def test_call_failure_with_confirmed_transport_cleanup_releases_lease(harness, monkeypatch):
    transport = harness.client.start()
    failure = MCPError("fixture write interrupted", code="MCP_CONNECTION_CLOSED")

    def failed_request(*args, **kwargs):
        assert transport.terminate(grace_seconds=0).confirmed
        raise failure

    monkeypatch.setattr(transport, "request", failed_request)
    with pytest.raises(MCPError) as result:
        harness.client.call_tool("fixture", {}, transport=transport)
    assert result.value is failure
    _assert_routes(harness, leases=0, listeners=0)

@pytest.mark.skipif(os.name != "posix", reason="本例验证 POSIX 管道 EPIPE 和 TERM/KILL 退出证明")
def test_real_epipe_terminates_original_stdio_tree_with_zero_grace(tmp_path, monkeypatch, record_property):
    """子进程完成握手后自行关闭 stdin，但保持 stdout 打开并继续运行，排除 EOF 收尾。"""
    marker = tmp_path / "stdin-closed"
    child = _MCP_CHILD + """
    elif message["method"] == "notifications/initialized":
        import os, signal, threading
        from pathlib import Path
        assert signal.getsignal(signal.SIGTERM) == signal.SIG_DFL
        os.close(0)
        Path(sys.argv[1]).touch()
        threading.Event().wait()
"""
    client = MCPStdioClient(_config(child, args=["-c", child, str(marker)]))
    cleanups = []
    terminate_tree = mcp_transport.terminate_process_tree

    def observe_tree(pid, proc, **kwargs):
        receipt = terminate_tree(pid, proc, **kwargs)
        cleanups.append((pid, proc, kwargs["grace_seconds"], kwargs["expected_birth_token"], receipt))
        return receipt

    monkeypatch.setattr(mcp_transport, "terminate_process_tree", observe_tree)
    try:
        transport = client.start()
        process = transport.binding.process
        wait_until(marker.is_file, 5, 0.01)
        assert process.poll() is None and transport.is_running()
        with pytest.raises(MCPError) as raised:
            client.call_tool("fixture", {}, transport=transport)
        assert raised.value.code == "MCP_CONNECTION_CLOSED" and raised.value.effect_outcome == "not_started"
        assert isinstance(raised.value.__cause__, BrokenPipeError) and raised.value.__cause__.errno == errno.EPIPE
        receipt = transport._receipt
        assert receipt is not None and receipt.confirmed and not transport.cleanup_unconfirmed()
        assert receipt.return_code == process.returncode in {-signal.SIGTERM, -signal.SIGKILL}
        if process.returncode == -signal.SIGKILL:
            assert receipt.method == "SIGTERM->SIGKILL"
        record_property("process_return_code", process.returncode)
        record_property("termination_method", receipt.method)
        assert client.stop() is receipt and client.stop() is receipt
        assert cleanups == [(process.pid, process, 0, transport.binding.birth_token, receipt)]
    finally:
        client.stop()
