"""受理停止后的同域新进程不能被原操作写停止意图或杀死。"""
import errno
import os
import shlex
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from functools import partial
from threading import Event

import pytest

from agent_py_agent.agent.common.cancellation import ToolCancelled
from agent_py_agent.agent.gateway_parts import background_resource_report as resources
from agent_py_agent.agent.gateway_parts import control_operation_service as operations
from agent_py_agent.agent.gateway_parts.control_operation_service import (
    drain_stop_obligations,
    read_gateway_control_operation,
)
from agent_py_agent.agent.tooling import pty_sessions as pty
from agent_py_agent.agent.tooling.background_process_launch import start_background_process
from agent_py_agent.agent.tooling.process_resource_stop import freeze_process_stop
from agent_py_agent.agent.tooling.process_scope import ProcessAccessScope, ProcessExecutionScope
from agent_py_agent.agent.tooling.process_session_cleanup import stop_process_session
from agent_py_agent.agent.tooling.process_session_store import (
    ProcessSessionStore,
    process_session_store_root,
)
from agent_py_agent.tests._managed_process_harness import managed_request
from agent_py_agent.tests.test_pty_turn_lifecycle import (
    _long_command,
    _start_session,
    _wait_pty_dead,
)
from agent_py_agent.tests.test_pty_turn_lifecycle import _unsandboxed_spawn as _unsandboxed_spawn
from agent_py_agent.tests.test_stop_convergence_state_machine import _request, _thread
from agent_py_agent.tests.test_stop_convergence_state_machine import gateway as gateway


def test_http_stop_preserves_later_same_scope_process(gateway, tmp_path, monkeypatch):
    agent, paths, _ = gateway
    thread = _thread(gateway)
    owner = str(agent.home_paths.owner_home_dir)
    scope = ProcessExecutionScope(owner, thread.thread_id, "root", "run", "attempt")
    store = ProcessSessionStore(process_session_store_root(owner, owner))
    request = managed_request(tmp_path / "commands",
                              access_scope=ProcessAccessScope(agent.home_paths.owner_id, thread.thread_id, owner),
                              execution_scope=scope, store_root=store.root)

    def close(hosted):
        if hosted.process.poll() is None:
            stop_process_session(store, hosted.record, host_process=hosted.process)
        hosted.process.wait(timeout=10)

    with ExitStack() as stack:
        def launch():
            hosted = start_background_process(request, startup_timeout_seconds=8)
            stack.callback(close, hosted)
            return hosted

        original = launch()
        original_id = original.record["session_id"]
        later = []
        freeze = resources.freeze_session_leftover_processes

        def register_after_manifest(*args, **kwargs):
            if not later:
                assert kwargs["allowed_session_ids"] == {original_id}
                later.append(launch())
            return freeze(*args, **kwargs)

        monkeypatch.setattr(resources, "freeze_session_leftover_processes", register_after_manifest)
        body = {"scope": "session", "message_id": "stop-managed-frozen"}
        code, answer = _request(gateway, "POST", "/client/turn-stop", body)
        assert code in (200, 202), answer
        original.process.wait(timeout=10)
        successor, = later
        assert successor.process.poll() is None
        assert store.load(original_id).record["stop_requested"] is True
        assert store.load(successor.record["session_id"]).record["stop_requested"] is False
        drain_stop_obligations(agent, paths)
        receipt = read_gateway_control_operation(paths, answer["operation_id"], read_only=True)
        assert receipt.stop_manifest["candidates"]["processes"] == [original_id]
        assert receipt.stop_manifest["acted"]["processes"] == [original_id]
        assert receipt.state == "completed"


@pytest.mark.skipif(os.name == "nt", reason="stdlib PTY requires POSIX")
def test_managed_manifest_does_not_stop_same_scope_pty(tmp_path, _unsandboxed_spawn):
    from agent_py_agent.agent.tooling.pty_sessions import pty_session_registry

    scope = ProcessExecutionScope(str(tmp_path), "thread", "root", "run", "attempt")
    session = _start_session(tmp_path, {"owner_home": str(tmp_path), "session_id": "thread", "root_task_id": "root",
                                        "run_id": "run", "attempt_id": "attempt"}, _long_command())
    try:
        narrow = freeze_process_stop(scope, session_ids=frozenset({"bg-missing"}))
        assert narrow.background_freeze_error == "FileNotFoundError"
        assert narrow.pty_session_ids == () and session.process.poll() is None
        broad = freeze_process_stop(scope)
        assert broad.pty_session_ids == (session.session_id,)
        _wait_pty_dead(session)
    finally:
        pty_session_registry.close(session.session_id)

def _pty_scope(scope):
    return {"owner_home": scope.owner_home, "session_id": scope.thread_id, "root_task_id": scope.root_task_id,
            "run_id": scope.run_id, "attempt_id": scope.attempt_id}


def _wait_for(check):
    deadline = time.monotonic() + 10
    while not check():
        assert time.monotonic() < deadline
        time.sleep(0.02)


@pytest.mark.skipif(os.name == "nt", reason="stdlib PTY requires POSIX")
@pytest.mark.parametrize("failure", ["before_delivery", "before_exit_commit"])
def test_http_prepared_pty_recovery_stops_original_and_preserves_successor(
    gateway, tmp_path, monkeypatch, _unsandboxed_spawn, failure,
):
    agent, paths, _ = gateway
    thread = _thread(gateway)
    owner = str(agent.home_paths.owner_home_dir)
    scope = ProcessExecutionScope(owner, thread.thread_id, "root", "run", "attempt")
    store = ProcessSessionStore(process_session_store_root(owner, owner))
    registry = pty.pty_session_registry
    request = managed_request(tmp_path / "managed", execution_scope=scope, store_root=store.root,
                              access_scope=ProcessAccessScope(agent.home_paths.owner_id, thread.thread_id, owner))
    with ExitStack() as stack:
        original = registry.start(_long_command(), tmp_path, run_scope=_pty_scope(scope))
        stack.callback(registry.close, original.session_id)
        managed = start_background_process(request, startup_timeout_seconds=8)
        stack.callback(managed.process.wait, timeout=10)
        stack.callback(stop_process_session, store, managed.record, host_process=managed.process)
        failed = []
        write_receipt = operations._stop_receipt_write
        retire = pty._retire_observed_session
        allow_exit = Event()

        def delayed_exit(registry, session):
            if session is original:
                assert allow_exit.wait(15)
            return retire(registry, session)

        def interrupt_once(paths, receipt):
            manifest = receipt.stop_manifest or {}
            selected = receipt.state == "executing" if failure == "before_delivery" else manifest.get("pty_exited")
            if selected and not failed:
                failed.append(receipt.operation_id)
                raise OSError(errno.EIO, "interrupted PTY receipt publication")
            write_receipt(paths, receipt)

        body = {"scope": "session", "message_id": "stop-pty-original"}
        with monkeypatch.context() as patch:
            patch.setattr(operations, "_stop_receipt_write", interrupt_once)
            if failure == "before_exit_commit":
                patch.setattr(pty, "_retire_observed_session", delayed_exit)
            try:
                code, _ = _request(gateway, "POST", "/client/turn-stop", body)
            finally:
                allow_exit.set()
            if failure == "before_delivery":
                assert code == 500
            else:
                assert code == 202
                _wait_pty_dead(original)
                original.retirement_future.result(timeout=10)
                assert len(failed) == 1
        operation_id, = failed
        persisted = read_gateway_control_operation(paths, operation_id, read_only=True)
        assert original.session_id not in (persisted.stop_manifest.get("pty_exited") or [])
        ref, = persisted.stop_manifest["pty_refs"]
        assert ref["session_id"] == original.session_id and ref["pid"] == original.process.pid
        if failure == "before_delivery":
            assert persisted.state == "prepared" and registry.stop_ref_state(ref) == "selected"
        else:
            # 原退出回执单次写失败；33个其它真实终端先后退役触发正式历史上限，再核同代证明仍在。
            for _ in range(pty._MAX_SESSION_COUNT + 1):
                other = registry.start(_long_command(), tmp_path, run_scope=_pty_scope(scope))
                registry.close(other.session_id)
                assert other.termination and other.termination.confirmed
            assert registry.stop_ref_state(ref) == "retired"
        command = shlex.join([sys.executable, "-u", "-c", "print('response:' + input()); input()"])
        successor = registry.start(command, tmp_path, run_scope=_pty_scope(scope))
        stack.callback(registry.close, successor.session_id)
        drain_stop_obligations(agent, paths)
        _wait_pty_dead(original)
        managed.process.wait(timeout=10)

        def complete():
            drain_stop_obligations(agent, paths)
            return read_gateway_control_operation(paths, operation_id, read_only=True).state == "completed"

        _wait_for(complete)
        receipt = read_gateway_control_operation(paths, operation_id, read_only=True)
        assert receipt.stop_manifest["pty_acted"] == receipt.stop_manifest["pty_exited"] == [original.session_id]
        assert receipt.stop_manifest["acted"]["processes"] == [managed.record["session_id"]]
        assert store.load(managed.record["session_id"]).record["stop_requested"]
        with registry._lock:
            pty._prune_finished_sessions(registry, keep_count=0)
        assert registry.stop_ref_state(ref) == "unknown"
        assert registry.write(successor.session_id, b"still-here\n") is successor
        _wait_for(lambda: b"response:still-here" in successor.read(0, 1024)[0])
        assert _request(gateway, "POST", "/client/turn-stop", body)[1]["control_state"] == "completed"


@pytest.mark.skipif(os.name == "nt", reason="stdlib PTY requires POSIX")
@pytest.mark.parametrize("published", [False, True])
def test_prepared_reservation_keeps_original_identity_after_pending_start(tmp_path, monkeypatch, _unsandboxed_spawn, published):
    registry = pty.PtySessionRegistry()
    scope = ProcessExecutionScope(str(tmp_path), "thread", "root", "run", "attempt")
    reserved, proceed = Event(), Event()
    spawn = registry._spawn

    def hold(*args):
        reserved.set()
        assert proceed.wait(10)
        return spawn(*args)

    monkeypatch.setattr(registry, "_spawn", hold)
    with ThreadPoolExecutor(1) as workers:
        future = workers.submit(registry.start, _long_command(), tmp_path, run_scope=_pty_scope(scope))
        try:
            assert reserved.wait(5)
            ref, = registry.freeze_stop_refs([scope])
            assert ref["pid"] == ref["started_at"] == 0
            delivered, observed = Event(), []

            def consume(proof):
                observed.append(proof["outcome"])
                delivered.set()
                return True

            registry.hold_stop_refs([ref], operation_id="op-a", consumer=consume)
            registry.hold_stop_refs([ref], operation_id="op-b")
            if published:
                proceed.set()
                future.result(5)
            assert registry.request_stop_refs([ref], operation_id="op-a") == (ref["session_id"],)
            proceed.set()
            if published:
                _wait_pty_dead(future.result())
            else:
                with pytest.raises(ToolCancelled):
                    future.result(5)
            outcome = "retired" if published else "not_started"
            assert delivered.wait(5) and observed == [outcome]
            assert registry.stop_ref_state(ref) == outcome
            registry.ack_stop_refs([ref], operation_id="op-a")
            registry.clear()
            assert registry.stop_ref_state(ref) == outcome
            registry.ack_stop_refs([ref], operation_id="op-b")
            registry.clear()
            assert registry.stop_ref_state(ref) == "unknown"
        finally:
            proceed.set()
            registry.clear()


@pytest.mark.skipif(os.name == "nt", reason="stdlib PTY requires POSIX")
def test_failed_stop_submit_does_not_claim_delivery_for_remaining_ptys(tmp_path, monkeypatch, _unsandboxed_spawn):
    registry = pty.PtySessionRegistry()
    scope = ProcessExecutionScope(str(tmp_path), "thread", "root", "run", "attempt")
    try:
        sessions = [registry.start(_long_command(), tmp_path, run_scope=_pty_scope(scope)) for _ in range(2)]
        refs = registry.freeze_stop_refs([scope])

        def fail(*args):
            raise OSError(errno.EIO, "stop submission unavailable")

        with monkeypatch.context() as patch:
            patch.setattr(pty, "_submit_pty_retirement", fail)
            with pytest.raises(OSError, match="stop submission unavailable"):
                registry.request_stop_refs(refs, operation_id="op")
        assert [registry.stop_ref_state(ref) for ref in refs] == ["selected", "selected"]
        assert all(s.process.poll() is None for s in sessions)
        assert set(registry.request_stop_refs(refs, operation_id="op")) == {s.session_id for s in sessions}
        for session in sessions:
            _wait_pty_dead(session)
        registry.ack_stop_refs(refs, operation_id="op")
    finally:
        registry.clear()


@pytest.mark.skipif(os.name == "nt", reason="stdlib PTY requires POSIX")
def test_retirement_consumers_ack_their_own_durable_proof(tmp_path, _unsandboxed_spawn):
    registry = pty.PtySessionRegistry()
    scope = ProcessExecutionScope(str(tmp_path), "thread", "root", "run", "attempt")
    seen = []
    try:
        session = registry.start(_long_command(), tmp_path, run_scope=_pty_scope(scope))
        ref, = registry.freeze_stop_refs([scope])

        def write(op, proof):
            assert proof["outcome"] == "retired" and proof["identity"]["pid"] == ref["pid"]
            seen.append(op)
            if op == "B" and seen.count(op) == 1:
                raise OSError(errno.EIO, "operation B receipt unavailable")
            (tmp_path / op).write_text(proof["session_id"])
            registry.ack_stop_refs([ref], operation_id=op)
            return True

        for op in ("A", "B"):
            consumer = partial(write, op)
            registry.hold_stop_refs([ref], operation_id=op, consumer=consumer)
            registry.hold_stop_refs([ref], operation_id=op, consumer=consumer)
        registry.request_stop_refs([ref], operation_id="A")
        session.retirement_future.result(timeout=10)
        assert (tmp_path / "A").read_text() == session.session_id and not (tmp_path / "B").exists()
        registry.clear()
        assert registry.stop_ref_state(ref) == "retired"
        registry.checkpoint_cleanup_proofs([session.session_id])
        assert seen == ["A", "B", "B"] and (tmp_path / "B").read_text() == session.session_id
        registry.clear()
        assert registry.stop_ref_state(ref) == "unknown"
    finally:
        registry.clear()
