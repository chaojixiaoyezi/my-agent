"""MCP 真实 stdio 管道的控制回复、写入事实与后台上下文回归。"""

import errno
import json
import logging
import os
import socket
import subprocess
import sys
import threading
import time
import weakref
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.tooling import mcp_transport
from agent_py_agent.agent.tooling.mcp_protocol import MCPError
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

pytestmark = pytest.mark.skipif(os.name != "posix", reason="受控 stdio 子进程需要继承独立测试套接字")

_MODEL_SCOPE = ContextVar("wave_m_mcp_model_scope", default=None)
_SERVER = """
import json
import socket
import sys
import threading

control = socket.socket(fileno=int(sys.argv[1]))

def emit():
    with control.makefile() as incoming:
        for line in incoming:
            for message in json.loads(line):
                print(json.dumps(message), flush=True)

threading.Thread(target=emit, daemon=True).start()
for line in sys.stdin:
    json.loads(line)
    control.sendall(line.encode())
"""


@pytest.fixture(params=[OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "ou_wave_m")],
                ids=["local-main", "feishu-owner"])
def mcp_pipe(request):
    owner = request.param
    cleanup = []
    host, child = socket.socketpair()
    with host, child:
        process = subprocess.Popen(
            [sys.executable, "-c", _SERVER, str(child.fileno())],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            pass_fds=(child.fileno(),), start_new_session=True, text=True, encoding="utf-8",
        )
        child.close()
        host.settimeout(5)
        transport = mcp_transport.MCPTransport(
            process, f"{owner.provider}-{owner.owner_id}", max_line_chars=1024 * 1024, connect_timeout=8,
            terminal_cleanup_observer=cleanup.append,
        )
        try:
            with host.makefile() as observed:
                yield SimpleNamespace(transport=transport, owner=owner, host=host, observed=observed, cleanup=cleanup)
        finally:
            transport.terminate()


def _emit(pipe, *messages):
    pipe.host.sendall((json.dumps(messages) + "\n").encode())


def _receive(pipe):
    return json.loads(pipe.observed.readline())


def _ping(message_id):
    return {"jsonrpc": "2.0", "id": message_id, "method": "ping"}


def _observe_waiting_writer(pipe, monkeypatch):
    transport = pipe.transport
    waiting = threading.Event()
    original = mcp_transport.bounded_mcp_lock

    def observe(lock, *args, **kwargs):
        if lock is transport.write_lock and threading.current_thread() is not transport.control_sender:
            waiting.set()
        return original(lock, *args, **kwargs)

    monkeypatch.setattr(mcp_transport, "bounded_mcp_lock", observe)
    return waiting


def test_mcp_workers_do_not_keep_model_context(mcp_pipe, monkeypatch):
    pipe = mcp_pipe
    transport = pipe.transport
    writer_contexts = []
    original = mcp_transport.MCPFrameWriter.write

    def observe(writer):
        writer_contexts.append(_MODEL_SCOPE.get())
        original(writer)

    monkeypatch.setattr(mcp_transport.MCPFrameWriter, "write", observe)

    class ModelScope:
        owner = pipe.owner

    def start_in_model_scope():
        scope = ModelScope()
        token = _MODEL_SCOPE.set(scope)
        try:
            def check_authority():
                assert _MODEL_SCOPE.get() is scope and scope.owner == pipe.owner

            transport.start_readers()
            transport.send({"jsonrpc": "2.0", "method": "notifications/initialized"}, authority_check=check_authority)
            return weakref.ref(scope)
        finally:
            _MODEL_SCOPE.reset(token)

    scope = start_in_model_scope()
    assert _receive(pipe)["method"] == "notifications/initialized"
    _emit(pipe, _ping("context"))
    assert _receive(pipe) == {"jsonrpc": "2.0", "id": "context", "result": {}}
    assert transport.reader.is_alive() and transport.stderr_reader.is_alive() and transport.control_sender.is_alive()
    assert scope() is None
    assert writer_contexts == [None, None]


def test_mcp_control_replies_do_not_block_inbound_and_take_next_write_turn(mcp_pipe, monkeypatch):
    pipe = mcp_pipe
    transport = pipe.transport
    transport.start_readers()
    with ThreadPoolExecutor(max_workers=2) as callers:
        first = callers.submit(transport.request, "tools/list", {}, timeout=8, parallel_safe=True)
        first_request = _receive(pipe)
        waiting = _observe_waiting_writer(pipe, monkeypatch)
        with transport.write_lock:
            second = callers.submit(transport.request, "tools/list", {}, timeout=8, parallel_safe=True)
            assert waiting.wait(3)
            _emit(pipe, _ping("first-ping"), _ping("second-ping"),
                  {"jsonrpc": "2.0", "id": first_request["id"], "result": "first response"})
            assert first.result(timeout=3) == "first response"
        assert _receive(pipe) == {"jsonrpc": "2.0", "id": "first-ping", "result": {}}
        assert _receive(pipe) == {"jsonrpc": "2.0", "id": "second-ping", "result": {}}
        second_request = _receive(pipe)
        assert second_request["method"] == "tools/list" and second_request["id"] != first_request["id"]
        _emit(pipe, {"jsonrpc": "2.0", "id": second_request["id"], "result": "second response"})
        assert second.result(timeout=3) == "second response"
    assert not transport.inbox.closed.is_set()


def test_mcp_control_overflow_retires_original_without_reclassifying_inflight(mcp_pipe, monkeypatch, caplog):
    pipe = mcp_pipe
    transport = pipe.transport
    transport.start_readers()
    with ThreadPoolExecutor(max_workers=2) as callers, caplog.at_level(logging.WARNING):
        sent = callers.submit(transport.request, "tools/list", {}, timeout=8, parallel_safe=True)
        assert _receive(pipe)["method"] == "tools/list"
        waiting = _observe_waiting_writer(pipe, monkeypatch)
        with transport.write_lock:
            unsent = callers.submit(transport.request, "tools/list", {}, timeout=8, parallel_safe=True)
            assert waiting.wait(3)
            _emit(pipe, *(_ping(f"ping-{number}") for number in range(17)))
            with pytest.raises(MCPError) as sent_error:
                sent.result(timeout=3)
            with pytest.raises(MCPError) as unsent_error:
                unsent.result(timeout=3)
    transport.reader.join(timeout=5)
    transport.control_sender.join(timeout=5)
    assert not transport.reader.is_alive() and not transport.control_sender.is_alive()
    assert sent_error.value.code == unsent_error.value.code == "MCP_CONNECTION_CLOSED"
    assert sent_error.value.effect_outcome == "unknown"
    assert unsent_error.value.effect_outcome == "not_started"
    assert "MCP_CONTROL_QUEUE_FULL，not_started" in caplog.text
    assert pipe.cleanup == [transport]
    assert transport.terminate().confirmed and pipe.cleanup == [transport]


def test_mcp_control_sender_honors_already_expired_receive_deadline(mcp_pipe, caplog):
    pipe = mcp_pipe
    transport = pipe.transport
    transport.start_readers()
    with caplog.at_level(logging.WARNING):
        transport.enqueue_control_reply({"jsonrpc": "2.0", "id": "expiry", "result": {}}, time.monotonic() - 1)
        transport.control_sender.join(timeout=5)
    assert not transport.control_sender.is_alive()
    assert transport.inbox.closed.is_set()
    assert "MCP_TIMEOUT，not_started" in caplog.text


@pytest.mark.parametrize("write_state,outcome", [("zero", "not_started"), ("partial", "unknown"),
                                                 ("unsettled", "unknown")])
def test_mcp_write_failure_outcome_uses_completed_byte_evidence(mcp_pipe, monkeypatch, write_state, outcome):
    transport = mcp_pipe.transport
    transport.start_readers()
    entered = threading.Event()
    release = threading.Event()
    original = os.write
    counts = []

    def write(fd, data):
        if threading.current_thread().name != f"mcp-writer-{transport.inbox.name}":
            return original(fd, data)
        entered.set()
        if write_state == "partial" and not counts:
            count = original(fd, data[:8])
            counts.append(count)
            return count
        if write_state == "unsettled":
            release.wait(timeout=5)
        raise BrokenPipeError(errno.EPIPE, "测试管道已断开")

    monkeypatch.setattr(os, "write", write)
    with ThreadPoolExecutor(max_workers=1) as caller:
        failed = caller.submit(transport.request, "tools/list", {}, timeout=5)
        try:
            assert entered.wait(3)
            if write_state == "unsettled":
                transport.revoke()
            with pytest.raises(MCPError) as error:
                failed.result(timeout=3)
        finally:
            release.set()
    assert error.value.code == "MCP_CONNECTION_CLOSED"
    assert error.value.effect_outcome == outcome
    assert transport.inbox.closed.is_set()
    assert counts == ([8] if write_state == "partial" else [])
