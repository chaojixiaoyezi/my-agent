"""已取得的原 PTY 退出证明通过回执跨进程，而同作用域后继不能替原 PTY 作证。"""
import errno
import json
import os
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from threading import Event, get_ident
from unittest.mock import patch

import pytest

from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import control_operation_service as operations
from agent_py_agent.agent.gateway_parts import stop_convergence
from agent_py_agent.agent.gateway_parts.io import read_json_file
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.tooling import pty_sessions as pty
from agent_py_agent.tests.test_pty_turn_lifecycle import _long_command
from agent_py_agent.tests.test_pty_turn_lifecycle import _unsandboxed_spawn as _unsandboxed_spawn
from agent_py_agent.tests.test_r4_stop_overdue_frozen_targets import _live_process
from agent_py_agent.tests.test_stop_convergence_state_machine import (
    _ALL_PROVEN,
    _receipt_path,
    _request,
    _thread,
)
from agent_py_agent.tests.test_stop_convergence_state_machine import gateway as gateway


def _cold_recover(workspace, original_path, recover):
    """新解释器使用同一宿主目录，验证本地新身份与持久回执的分界。"""
    agent = SimpleAgent(AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False), Path(workspace))
    paths = gateway_paths(agent)
    op = Path(original_path).stem
    assert operations.gateway_control_operation_path(paths, op) == Path(original_path)
    receipt = operations.read_gateway_control_operation(paths, op, read_only=True)
    ref, = receipt.stop_manifest["pty_refs"]
    registry = pty.pty_session_registry
    assert registry.stop_ref_state(ref) == "unknown"
    if recover:
        deadline = time.monotonic() + 10
        while receipt.state != "completed" and time.monotonic() < deadline:
            delay = operations.drain_stop_obligations(agent, paths)
            receipt = operations.read_gateway_control_operation(paths, op, read_only=True)
            if receipt.state != "completed":
                time.sleep(min(delay or 0.02, 0.1))
    else:
        # 冷进程中实际退出一个同域 PTY，随后原证明仍须点名旧 PTY。
        run_scope = {**ref["scope"], "session_id": ref["scope"]["thread_id"]}
        with patch.object(pty, "_sandbox_exec", lambda command, *a, **kw: (command, True)):
            successor = registry.start(_long_command(), Path(workspace), run_scope=run_scope)
        try:
            assert registry.freeze_stop_refs([successor.execution_scope])[0]["scope"] == ref["scope"]
            assert successor.process.pid != ref["pid"]
        finally:
            registry.close(successor.session_id)
        assert successor.termination.confirmed and registry.stop_ref_state(ref) == "unknown"
    facts = stop_convergence.evaluate_stop_proofs(agent, paths, operations._receipt_scope(receipt), receipt.stop_manifest)
    return {"state": receipt.state, "facts": facts, "pid": os.getpid()}


def _fresh(workspace, path, *, recover):
    script = ("import json,sys; from agent_py_agent.tests.test_r4_stop_pty_cold_proof import _cold_recover; "
              "print(json.dumps(_cold_recover(sys.argv[1],sys.argv[2],sys.argv[3]=='1')))")
    reply = subprocess.run([sys.executable, "-c", script, str(workspace), str(path), "1" if recover else "0"],
                           check=True, capture_output=True, text=True, timeout=30)
    result = json.loads(reply.stdout)
    assert result["pid"] != os.getpid()
    return result


@pytest.mark.skipif(os.name == "nt", reason="stdlib PTY requires POSIX")
@pytest.mark.parametrize("fail_first_commit", [False, True])
def test_original_pty_checkpoints_after_http_return_before_cold_recovery(
    gateway, tmp_path, monkeypatch, _unsandboxed_spawn, fail_first_commit,
):
    agent, paths, _ = gateway
    thread = _thread(gateway)
    registry = pty.pty_session_registry
    entered, release, failed, committed = (Event() for _ in range(4))
    committed_by = []
    with ExitStack() as stack:
        managed_id, managed_process, store = stack.enter_context(_live_process(agent, thread.thread_id, tmp_path / "managed"))
        scope = store.load(managed_id).record["execution_scope"]
        original = registry.start(_long_command(), tmp_path, run_scope={**scope, "session_id": thread.thread_id})
        stack.callback(registry.close, original.session_id)
        stack.callback(release.set)
        retire, publish = pty._retire_observed_session, operations._stop_receipt_write

        def delay_retirement(registry, session):
            if session is original:
                entered.set()
                assert release.wait(45)
            return retire(registry, session)

        def publish_exit(paths, receipt):
            scoped = original.session_id in (receipt.stop_manifest or {}).get("pty_exited", ())
            if scoped and fail_first_commit:
                if not failed.is_set():
                    failed.set()
                    raise OSError(errno.EIO, "单次 PTY 退出证明写入失败")
            publish(paths, receipt)
            if scoped:
                committed_by.append(get_ident())
                committed.set()

        monkeypatch.setattr(pty, "_retire_observed_session", delay_retirement)
        monkeypatch.setattr(operations, "_stop_receipt_write", publish_exit)
        code, response = _request(gateway, "POST", "/client/turn-stop", {"scope": "session", "message_id": "cold-proof"})
        assert code == 202 and entered.wait(5)
        path = _receipt_path(gateway, response["operation_id"])
        manifest = read_json_file(path)["stop_manifest"]
        ref, = manifest["pty_refs"]
        assert ref["session_id"] == original.session_id and ref["pid"] == original.process.pid
        assert manifest["pty_acted"] == [original.session_id] and not manifest.get("pty_exited")
        managed_process.wait(timeout=10)
        cold = _fresh(tmp_path, path, recover=False)
        assert [item for item in cold["facts"]["pending"] if item["kind"] == "pty"] == [
            {"kind": "pty", "id": original.session_id, "missing": ["physical_exit", "terminal_committed", "capacity_released"]}]
        release.set()
        original.process.wait(timeout=10)
        if fail_first_commit:
            assert failed.wait(5)
            assert registry.stop_ref_state(ref) == "retired"
            assert not read_json_file(path)["stop_manifest"].get("pty_exited")
            original.retirement_future.result(5)
            operations.drain_stop_obligations(agent, paths)
            assert get_ident() in committed_by
        assert committed.wait(5), "原退出已经发生，未调用同进程停止车道或 GET 时，磁盘回执仍缺证明"
        assert read_json_file(path)["stop_manifest"]["pty_exited"] == [original.session_id]
        recovered = _fresh(tmp_path, path, recover=True)
        assert recovered["state"] == "completed" and recovered["facts"]["proofs"] == _ALL_PROVEN

@pytest.mark.skipif(os.name == "nt", reason="stdlib PTY requires POSIX")
def test_cold_resume_preserves_independent_pty_retirement_in_prepared_stop(
    gateway, tmp_path, monkeypatch, _unsandboxed_spawn,
):
    agent, paths, _ = gateway
    thread = _thread(gateway)
    registry = pty.pty_session_registry
    with ExitStack() as stack:
        managed_id, process, store = stack.enter_context(_live_process(agent, thread.thread_id, tmp_path / "managed"))
        scope = store.load(managed_id).record["execution_scope"]
        original = registry.start(_long_command(), tmp_path, run_scope={**scope, "session_id": thread.thread_id})
        stack.callback(registry.close, original.session_id)
        publish = operations._stop_receipt_write
        operation_ids, saved = [], Event()

        def fault_executing(paths, receipt):
            if receipt.state == "executing" and not operation_ids:
                operation_ids.append(receipt.operation_id)
                raise OSError(errno.EIO, "executing 未持久化")
            publish(paths, receipt)
            if original.session_id in (receipt.stop_manifest or {}).get("pty_exited", ()):
                saved.set()

        monkeypatch.setattr(operations, "_stop_receipt_write", fault_executing)
        code, _ = _request(gateway, "POST", "/client/turn-stop", {"scope": "session", "message_id": "prepared-pty"})
        assert code == 500
        op, = operation_ids
        prepared = operations.read_gateway_control_operation(paths, op, read_only=True)
        assert prepared.state == "prepared" and not prepared.stop_manifest.get("pty_acted")
        ref, = prepared.stop_manifest["pty_refs"]
        assert registry.stop_ref_state(ref) == "selected"
        registry.close(original.session_id)
        assert original.termination.confirmed and saved.wait(5)
        receipt = operations.read_gateway_control_operation(paths, op, read_only=True)
        assert receipt.state == "prepared" and receipt.stop_manifest["acted"] is None
        assert not receipt.stop_manifest["frozen_at"] and receipt.stop_manifest["pty_exited"] == [original.session_id]
        assert process.poll() is None and not store.load(managed_id).record["stop_requested"]
        result = _fresh(tmp_path, _receipt_path(gateway, op), recover=True)
        assert result["state"] == "completed" and result["facts"]["proofs"] == _ALL_PROVEN
        process.wait(10)
        assert store.load(managed_id).record["stop_requested"]
