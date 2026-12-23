"""原代无法再投递时保留缺证结论，停止车道和保留扫描均可结清。"""
import errno
import json
import os
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from threading import Event
from unittest.mock import patch

import pytest

from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import control_operation_service as operations
from agent_py_agent.agent.gateway_parts import stop_convergence
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.io import read_json_file
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.tooling import pty_sessions as pty
from agent_py_agent.tests.test_pty_turn_lifecycle import _long_command
from agent_py_agent.tests.test_pty_turn_lifecycle import _unsandboxed_spawn as _unsandboxed_spawn
from agent_py_agent.tests.test_r4_stop_overdue_frozen_targets import _live_process
from agent_py_agent.tests.test_stop_convergence_state_machine import (
    _obligations,
    _receipt_path,
    _request,
    _thread,
)
from agent_py_agent.tests.test_stop_convergence_state_machine import gateway as gateway


def _retention_after_deadline(gateway, operation_id):
    agent, paths, _ = gateway
    receipt = _receipt_path(gateway, operation_id)
    now = time.time()
    with patch.object(stop_convergence, "STOP_CONVERGENCE_DEADLINE_SECONDS", 0), patch.object(stop_convergence, "_INDEXES", {}):
        operations.drain_stop_obligations(agent, paths)
        row = read_json_file(receipt)
        after_drain = _obligations(gateway)
        code, projection = _request(gateway, "GET", f"/control-status/{operation_id}")
        after_get = _obligations(gateway)
        operations.prune_terminal_control_operations(paths, now=now, retention_days=365, max_ms=1000)
        assert receipt.is_file()
        after_retain = _obligations(gateway)
        # 离上次清理隔了一年多：头一天只记日期、什么都不清，第二天起照常。
        operations.prune_terminal_control_operations(paths, now=now + 399 * 86400, retention_days=365, max_ms=1000)
        assert receipt.is_file()
        retired = operations.prune_terminal_control_operations(
            paths, now=now + 400 * 86400, retention_days=365, max_ms=1000)
        assert row["state"] == projection["control_state"] == "physical_exit_unconfirmed" and code == 200
        assert not row["result"]["details"]["convergence"]["proofs"]["physical_exit"]
        assert not projection["details"]["convergence"]["proofs"]["physical_exit"]
        assert (after_drain, after_get, after_retain, _obligations(gateway), retired["removed"]) == ([], [], [], [], 1)
        assert not row["stop_manifest"].get("pending_first_delivery") and not receipt.exists()
        assert _request(gateway, "GET", f"/control-status/{operation_id}")[0] == 404
        assert not _obligations(gateway)
        return row


def _foreign_registry_recovery(workspace, op):
    agent = SimpleAgent(AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False), Path(workspace))
    paths = gateway_paths(agent)
    registry = pty.pty_session_registry
    manifest = operations.read_gateway_control_operation(paths, op, read_only=True).stop_manifest
    ref, = manifest["pty_refs"]
    assert registry.stop_ref_state(ref) == "unknown"
    with patch.object(pty, "_sandbox_exec", lambda command, *a, **kw: (command, True)), ExitStack() as stack:
        successor = registry.start(_long_command(), Path(workspace),
                                   run_scope={**ref["scope"], "session_id": ref["scope"]["thread_id"]})
        stack.callback(registry.close, successor.session_id)
        frozen, = registry.freeze_stop_refs([successor.execution_scope])
        assert frozen["scope"] == ref["scope"] and frozen["registry_id"] != ref["registry_id"]
        server = GatewayHTTPServer(0, paths, params=GatewayHTTPServerParams(agent=agent))
        server.start()
        stack.callback(server.stop)
        row = _retention_after_deadline((agent, paths, server), op)
        assert registry.stop_ref_state(frozen) == "selected" and successor.process.poll() is None
        assert row["stop_manifest"]["pty_refs"] == [ref]
        assert row["stop_manifest"]["fence_errors"]["pty_delivery"] == "foreign_registry"
        assert not row["stop_manifest"].get("pty_exited")
        return {"pid": os.getpid(), "sent": row["stop_manifest"].get("pty_acted", [])}


@pytest.mark.skipif(os.name == "nt", reason="stdlib PTY requires POSIX")
@pytest.mark.parametrize("sent", [False, True], ids=["not_delivered", "delivered_no_exit"])
def test_cold_gateway_retires_unprovable_original_pty(gateway, tmp_path, monkeypatch, _unsandboxed_spawn, sent):
    agent, _, _ = gateway
    thread = _thread(gateway)
    release = Event()
    registry = pty.pty_session_registry
    with ExitStack() as stack:
        sid, _, store = stack.enter_context(_live_process(agent, thread.thread_id, tmp_path / "managed"))
        scope = store.load(sid).record["execution_scope"]
        original = registry.start(_long_command(), tmp_path, run_scope={**scope, "session_id": thread.thread_id})
        stack.callback(registry.close, original.session_id)
        stack.callback(release.set)
        retire, write = pty._retire_observed_session, operations._stop_receipt_write
        interrupted = []

        def wait_before_exit(registry, session):
            if session is original:
                release.wait()
            return retire(registry, session)

        def fail_before_delivery(paths, receipt):
            if not sent and receipt.state == "executing" and not interrupted:
                interrupted.append(receipt.operation_id)
                raise OSError(errno.EIO, "原 stop 尚未首次投递")
            return write(paths, receipt)

        monkeypatch.setattr(pty, "_retire_observed_session", wait_before_exit)
        monkeypatch.setattr(operations, "_stop_receipt_write", fail_before_delivery)
        code, response = _request(gateway, "POST", "/client/turn-stop", {"scope": "session", "message_id": "stop-old"})
        assert code == (202 if sent else 500)
        op = response["operation_id"] if sent else interrupted[0]
        manifest = read_json_file(_receipt_path(gateway, op))["stop_manifest"]
        assert bool(manifest.get("pty_acted")) is sent and not manifest.get("pty_exited")
        # 新解释器加载本测试所在的同版包。旧进程保活只用于最终回收，冷车道无法访问其注册表。
        script = ("import json,sys; sys.path.insert(0,sys.argv[1]); "
                  "from agent_py_agent.tests.test_r4_stop_undeliverable import _foreign_registry_recovery; "
                  "print(json.dumps(_foreign_registry_recovery(sys.argv[2],sys.argv[3])))")
        child = subprocess.run([sys.executable, "-c", script, str(Path(__file__).resolve().parents[2]),
                                str(tmp_path), op], capture_output=True, text=True)
        assert child.returncode == 0, child.stderr
        result = json.loads(child.stdout)
        assert result["pid"] != os.getpid() and result["sent"] == ([original.session_id] if sent else [])


def test_original_request_temporarily_missing_has_one_frozen_delivery_window(gateway, monkeypatch):
    from unittest.mock import Mock

    from agent_py_agent.agent.concurrency.interrupt import (
        register_interrupt_wakeup,
        register_interruptible,
    )
    from agent_py_agent.agent.conversation.control_commands import (
        conversation_request_interrupt_name,
    )
    from agent_py_agent.tests.test_r4_stop_prepared_recovery import _bound_request

    agent, paths, _ = gateway
    claim, _, _ = _bound_request(gateway, _thread(gateway))
    window = 37
    monkeypatch.setattr(agent.config, "gateway_stop_late_proof_window_seconds", window, raising=False)
    write = operations._stop_receipt_write
    received = []

    def fail_executing(paths, receipt):
        if receipt.state == "executing" and not received:
            received.append(receipt.operation_id)
            raise OSError(errno.EIO, "原物理回合尚未收到取消")
        write(paths, receipt)

    cancelled = Event()
    with register_interruptible(conversation_request_interrupt_name(claim.request_id)), register_interrupt_wakeup(cancelled):
        with monkeypatch.context() as fault:
            fault.setattr(operations, "_stop_receipt_write", fail_executing)
            assert _request(gateway, "POST", "/client/turn-stop", {"message_id": "bounded-missing"})[0] == 500
        op, = received
        receipt_path = _receipt_path(gateway, op)
        start = read_json_file(receipt_path)["stop_manifest"]["stop_started_at"]
        target_before = claim.path.read_bytes()
        held = paths.root / "original-request.held"
        claim.path.rename(held)
        try:
            clock = Mock(wraps=time)
            window_now = start + 1
            clock.time.side_effect = lambda: window_now
            monkeypatch.setattr(stop_convergence, "time", clock)
            monkeypatch.setattr(operations, "time", clock)
            monkeypatch.setattr(stop_convergence, "STOP_CONVERGENCE_DEADLINE_SECONDS", 0)
            operations.drain_stop_obligations(agent, paths)
            window_now = start + window - 1
            operations.drain_stop_obligations(agent, paths)
            pending = read_json_file(receipt_path)
            assert pending["state"] == "physical_exit_unconfirmed" and pending["stop_manifest"]["pending_first_delivery"]
            assert _obligations(gateway) == [op] and not cancelled.is_set()
            before_get = receipt_path.read_bytes()
            for _ in range(2):
                code, result = _request(gateway, "GET", f"/control-status/{op}")
                assert code == 200 and result["control_state"] == "physical_exit_unconfirmed"
            assert receipt_path.read_bytes() == before_get
            window_now = start + window + 1
            final = _retention_after_deadline(gateway, op)
            assert final["stop_manifest"]["late_proof_window_seconds"] == window
            assert final["stop_manifest"]["fence_errors"]["first_delivery"] == "window_expired"
            assert not any(final["result"]["details"]["convergence"]["proofs"].values())
            assert held.read_bytes() == target_before and not cancelled.is_set()
        finally:
            held.rename(claim.path)
