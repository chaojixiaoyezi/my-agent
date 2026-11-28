"""经真实回环验证同源状态的公开诊断与获授权的详细诊断。"""
import json
import sqlite3
import sys
import time
from contextlib import closing

import pytest

from agent_py_agent.agent.gateway_parts import http_handlers, status_health
from agent_py_agent.agent.gateway_parts.loop_health import GatewayLoopHealth
from agent_py_agent.tests.test_gateway_identity_trust import _TOKEN, _server
from agent_py_agent.tests.test_v13_w2_status_result_contract import _wire


@pytest.mark.parametrize("source", ["running", "state_load_error", "server_error", "adapter_facts_error", "health_error"])
def test_status_wire_keeps_source_facts_and_withholds_paths(tmp_path, monkeypatch, source):
    server = _server(tmp_path)
    server.paths.root.mkdir(parents=True, exist_ok=True)
    sentinel = str(tmp_path / "private-host-prefix")
    state = {"status": "running", "runtime_prefix": sentinel}
    server.paths.state.write_text(json.dumps(state))

    def broken(*args):
        raise PermissionError(13, "private-status-source-detail", sentinel)

    if source == "state_load_error":
        server.paths.state.write_bytes(b"{broken JSON")
    elif source == "server_error":
        try:
            broken()
        except PermissionError as exc:
            server._record_serve_error(exc)
    elif source == "adapter_facts_error":
        monkeypatch.setattr(http_handlers, "adapter_process_facts", broken)
    elif source == "health_error":
        monkeypatch.setattr(status_health, "status_health", broken)

    server.start()
    try:
        deadline = time.monotonic() + 10
        while True:
            code, trusted = _wire(server, "/status", credential=_TOKEN)
            assert code == 200
            if source in trusted or (source == "running" and trusted.get("runtime_prefix") == sentinel):
                break
            assert time.monotonic() < deadline, trusted
            time.sleep(0.01)
        code, public = _wire(server, "/status", credential="")
        assert code == 200
        assert trusted["build_identity"]["runtime_prefix"] == sys.prefix
        for field in ("version", "git_sha"):
            assert public["build_identity"][field] == trusted["build_identity"][field]
        if source != "state_load_error":
            assert trusted["runtime_prefix"] == sentinel
        assert public["build_identity"]["runtime_prefix"] == public["runtime_prefix"] == ""
        public_wire = json.dumps(public)
        assert sentinel not in public_wire and str(server.paths.state) not in public_wire
        if source != "running":
            original, safe = trusted[source], public[source]
            assert safe["context"] == original["context"]
            assert safe["error_type"] == original["error_type"]
            assert safe["category"] == original["category"] and safe.get("error_code") == original.get("error_code")
            assert safe["recoverable"] == original["recoverable"]
            assert source in safe["next_action"] and "GET /status" in safe["next_action"]
            assert not (safe.keys() & {"message", "path", "operator_message", "model_message"})
            if source == "state_load_error":
                assert original["path"] == str(server.paths.state) and original["error_type"] == "JSONDecodeError"
            else:
                assert original["error_type"] == "PermissionError" and "private-status-source-detail" in original["message"]
            assert "private-status-source-detail" not in public_wire
    finally:
        server.stop()

@pytest.mark.parametrize("source", ["dispatcher_exit_error", "last_loop_error_print_failure", "last_dispatch_tick_error"])
def test_status_wire_loop_failure_keeps_type_and_time(tmp_path, monkeypatch, source):
    server = _server(tmp_path)
    health = GatewayLoopHealth()
    monkeypatch.setattr(http_handlers, "loop_health", health)
    path = str(tmp_path / "private-worker-file")
    exc = FileNotFoundError(2, "private-worker-detail", path)
    context = "gateway_request_loop.tick"
    if source == "dispatcher_exit_error":
        health.mark_exited(exc, context)
    elif source == "last_dispatch_tick_error":
        health.note_loop_error("dispatcher", context, exc)
    else:
        health.note_print_failure(context, exc)
    server.start()
    try:
        deadline = time.monotonic() + 10
        while True:
            code, trusted = _wire(server, "/status", credential=_TOKEN)
            assert code == 200
            if trusted.get(source):
                break
            assert time.monotonic() < deadline
            time.sleep(0.01)
        code, public = _wire(server, "/status", credential="")
        assert code == 200
        original, safe = trusted[source], public[source]
        assert path in original["message"] and original["type"] == "FileNotFoundError"
        assert (safe["context"], safe["type"], safe["at"]) == (context, original["type"], original["at"])
        assert source in safe["next_action"] and path not in json.dumps(public)
        assert "private-worker-detail" not in json.dumps(public)
        if source == "last_dispatch_tick_error":
            nested = public["last_loop_errors"]["dispatcher"]
            assert nested["context"] == context and nested["type"] == original["type"]
    finally:
        server.stop()

def test_public_loop_error_retains_both_sqlite_cause_code_fields():
    from agent_py_agent.agent.gateway_parts.status_publication import public_status_payload

    health = GatewayLoopHealth()
    with closing(sqlite3.connect(":memory:")) as conn, pytest.raises(RuntimeError) as captured:
        try:
            conn.execute("SELECT * FROM internal_diagnostic_table")
        except sqlite3.OperationalError as exc:
            raise RuntimeError(str(exc)) from exc
    health.note_loop_error("dispatcher", "gateway_request_loop.tick", captured.value)
    private = health.snapshot()["last_dispatch_tick_error"]
    assert "internal_diagnostic_table" in private["message"]
    public = public_status_payload({"last_dispatch_tick_error": private})["last_dispatch_tick_error"]
    for key in ("sqlite_error_code", "cause_sqlite_errorcode", "sqlite_error_name", "cause_sqlite_errorname"):
        assert public[key] == private[key]
    assert "internal_diagnostic_table" not in json.dumps(public)
