"""原号退回与结果查询交错时，未核实的调用者也只收到既有拒绝回执。"""
import json

import pytest

from agent_py_agent.agent.gateway_parts import http_handlers
from agent_py_agent.agent.gateway_parts.io import GatewayJsonReadReport
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.test_gateway_identity_trust import _server
from agent_py_agent.tests.test_gateway_result_requeue import _result


@pytest.mark.parametrize("channel", ["feishu", "local"])
@pytest.mark.parametrize("early", [True, False])
@pytest.mark.parametrize("foreign", ["user", "channel"])
def test_requeued_unowned_result_is_denied(tmp_path, monkeypatch, channel, early, foreign):
    server = _server(tmp_path)
    paths = server.paths
    queued, running = paths.inbox / "one.json", paths.processing / "one.json"
    read = http_handlers.read_json_snapshot
    request = {
        "id": "one", "kind": "ask", "user_id": "bob" if foreign == "user" else "alice",
        "metadata": {"channel": channel if foreign == "user" else "another"},
    }

    def interleave(path, *, context):
        if path == queued:
            kept_files.move(queued, running)
            result = read(path, context=context)
            if early:
                kept_files.move(running, queued)
            return result
        if path == running:
            kept_files.move(running, queued)
        return read(path, context=context)

    with kept_files.writable_process_scope(True):
        kept_files.enable_gateway_on_startup(paths.root)
        kept_files.write(queued, json.dumps(request).encode())
        server.start()
        try:
            denial = _result(server, channel, "one")
            assert denial[0] == 403
            monkeypatch.setattr(http_handlers, "read_json_snapshot", interleave)
            assert _result(server, channel, "one") == denial
        finally:
            server.stop()


@pytest.mark.parametrize("channel", ["feishu", "local"])
@pytest.mark.parametrize("source", ["queued", "terminal"])
def test_transient_result_needs_request_identity(tmp_path, monkeypatch, channel, source):
    server = _server(tmp_path)
    paths = server.paths
    queued = paths.inbox / "one.json"
    path = queued if source == "queued" else paths.terminal / "one.json"
    original = {"id": "one", "kind": "ask", "metadata": {"channel": channel}}
    with kept_files.writable_process_scope(True):
        kept_files.enable_gateway_on_startup(paths.root)
        kept_files.write(queued, json.dumps(dict(original, user_id="bob")).encode())
        server.start()
        try:
            denial = _result(server, channel, "one")
            assert denial[0] == 403
            if path != queued:
                kept_files.move(queued, path)

            def reading(record, **options):
                assert record == path
                return GatewayJsonReadReport({}, {"error": "busy"}, transient=True)

            name = "read_json_snapshot" if source == "queued" else "read_gateway_terminal_envelope_report"
            monkeypatch.setattr(http_handlers, name, reading)
            for record in (dict(original, user_id="bob"), original, dict(original, id="other", user_id="alice"),
                           dict(original, user_id="alice", metadata={"channel": "elsewhere"})):
                kept_files.write(path, json.dumps(record).encode())
                assert _result(server, channel, "one") == denial
            kept_files.write(path, json.dumps(dict(original, user_id="alice")).encode())
            code, body = _result(server, channel, "one")
            assert code == 503 and body["status"] == "waiting"
        finally:
            server.stop()
