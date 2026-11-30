from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import plugin_runtime
from agent_py_agent.agent.attempt.egress_broker import SandboxEgressPlan
from agent_py_agent.agent.attempt.netns_egress import default_netns_manager
from agent_py_agent.agent.plugin_runtime import PluginMCPClient
from agent_py_agent.agent.plugin_sandbox import plugin_owner_egress_record
from agent_py_agent.agent.tooling.mcp_protocol import MCPError
from agent_py_agent.agent.tooling.process_registry import ProcessRegistry, process_registry
from agent_py_agent.agent.tooling.process_scope import ProcessAccessScope
from agent_py_agent.agent.tooling.process_session_store import process_session_store_root
from agent_py_agent.agent.tooling.shell import ShellTool, ShellToolOptions
from agent_py_agent.agent.user_space.owner_resolver import resolve_owner_home
from agent_py_agent.tests.slo.load import wait_until
from agent_py_agent.tests.test_mcp_client import _ECHO_SERVER
from agent_py_agent.tests.test_plugin_legacy_launch_guard import restricted_activation

_needs_native_netns = pytest.mark.skipif(
    sys.platform != "linux" or os.environ.get("MY_AGENT_R9_NATIVE_NETNS_TEST") != "1",
    reason="需要在隔离 Linux 容器中启用真实 L2 工具及能力",
)


@pytest.mark.parametrize("handed_off", [True, False])
def test_managed_egress_waits_for_original_process_and_reaps_without_gc(monkeypatch, handed_off):
    from agent_py_agent.agent.tooling import process_registry as registry_module

    registry = ProcessRegistry()
    checked = Event()
    first_handoff = Event()
    released = Event()
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as original:
        real_poll = original.poll

        def poll():
            result = real_poll()
            checked.set()
            return result

        monkeypatch.setattr(original, "poll", poll)
        token = registry_module.capture_process_birth_token(original.pid)
        assert token
        real_probe = registry_module._process_instance_terminated

        def born_process_terminated(pid, birth):
            assert (pid, birth) == (original.pid, token)
            checked.set()
            return real_probe(pid, birth)

        monkeypatch.setattr(registry_module, "_process_instance_terminated", born_process_terminated)
        plan = SandboxEgressPlan(True)

        def handoff():
            if not first_handoff.is_set():
                first_handoff.set()
                return False
            released.set()
            return True

        plan._netns_handle_box[0] = SimpleNamespace(request_cleanup=handoff)
        registry.retain_managed_egress({"pid": original.pid, "pid_birth_token": token},
                                       original if handed_off else None, plan)
        try:
            assert checked.wait(5)
            assert not first_handoff.is_set()
        finally:
            original.stdin.close()
            original.wait(timeout=5)
        assert released.wait(5)
        assert original.returncode == 0


def _restrict_test_owner_egress(owner):
    owner.home_dir.mkdir(parents=True, exist_ok=True)
    (owner.home_dir / "permissions.json").write_text(
        '{"schema_version":"permissions.v1","network":{"enabled":true,"egress":{"mode":"allowlist","allow":["192.0.2.9:443"]}}}',
        encoding="utf-8",
    )


def test_plugin_deployment_config_never_inherits_host_private_grants(tmp_path):
    owner = resolve_owner_home(tmp_path)
    _restrict_test_owner_egress(owner)
    config = SimpleNamespace(allowed_private_hosts=["private.example.test"], netns_audit_flush_max_events=19)
    record = plugin_owner_egress_record(owner, config=config)
    assert record["private_grants"] == []
    assert record["netns_config"]["audit_flush_max_events"] == 19
    assert record["allow"] == ["192.0.2.9:443"]


@_needs_native_netns
def test_native_plugin_initializes_in_each_exact_l2_namespace(tmp_path, monkeypatch):
    monkeypatch.setenv("MY_AGENT_EGRESS_LAYER", "netns")
    monkeypatch.setenv("MY_AGENT_NETNS_LEASE_DIR", str(tmp_path / "leases"))
    manager = default_netns_manager()
    _, owner, entry, _ = restricted_activation(tmp_path, mode="wide")
    _restrict_test_owner_egress(owner)
    script = _ECHO_SERVER.replace('"name": "echo-server"', '"name": "netns-fixture"')
    monkeypatch.setattr(plugin_runtime, "_launch_argv", lambda *_: (sys.executable, ["-c", script], tmp_path))
    client = PluginMCPClient(owner, entry, process_sandbox=True)
    assert manager.active_count() == 0
    try:
        names = []
        for connect in (client.start, client.reconnect):
            try:
                transport = connect()
            except MCPError as exc:
                failed = client._transport
                if failed is not None:
                    failed.stderr_reader.join(timeout=2)
                    exc.add_note("\n".join(failed.inbox.stderr._lines))
                raise
            plan = client._source_egress[1]
            name = plan.netns_handle.topology.netns_name
            assert transport.server_info["name"] == "netns-fixture"
            assert manager.active_count() == 1
            names.append(name)
            child_pid = transport.binding.managed.hosted.record["child_pid"]
            namespace = Path("/var/run/netns") / name
            assert namespace.stat().st_ino == Path(f"/proc/{child_pid}/ns/net").stat().st_ino
            assert namespace.stat().st_ino != Path("/proc/self/ns/net").stat().st_ino
            assert client.disconnect(transport=transport).confirmed
            assert manager.active_count() == 0
            assert not namespace.exists()
        assert len(set(names)) == 2
    finally:
        assert client.stop().confirmed


@_needs_native_netns
def test_native_shell_retires_network_before_historical_record_is_forgotten(tmp_path, monkeypatch):
    monkeypatch.setenv("MY_AGENT_EGRESS_LAYER", "netns")
    monkeypatch.setenv("MY_AGENT_NETNS_LEASE_DIR", str(tmp_path / "leases"))
    owner = resolve_owner_home(tmp_path / "home")
    _restrict_test_owner_egress(owner)
    plan_record = plugin_owner_egress_record(owner)
    tool = ShellTool(tmp_path, options=ShellToolOptions(owner_scope_root=str(owner.home_dir)))
    tool._sandbox_network_egress = plan_record
    manager = default_netns_manager()
    scope = ProcessAccessScope(owner.owner_id, "fixture", str(owner.home_dir))
    outcome = tool._start_background_command("printf 'r9-l2-bg'", tmp_path, (None, None, None), access_scope=scope)
    assert outcome.ok, outcome
    result = json.loads(outcome.output)
    session_id = result["session_id"]
    store_root = process_session_store_root(tmp_path, owner.home_dir)

    def drained():
        manager.retry_pending(max_entries=1, deadline=time.monotonic() + 1)
        return manager.active_count() == 0

    assert tool._sandbox_egress_fact.startswith("netns:")
    wait_until(drained, 8, 0.02)
    historical = process_registry.get(session_id, scope, store_root)
    assert historical is not None and historical.is_terminal()
    assert Path(result["output_file"]).read_text(encoding="utf-8") == "r9-l2-bg"
