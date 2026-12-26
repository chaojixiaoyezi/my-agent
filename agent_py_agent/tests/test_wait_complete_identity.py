"""结果等待回执只发给身份完整的原请求者。已提交的历史正文仍按旧规则读。"""
import json
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import http_handlers
from agent_py_agent.agent.gateway_parts.durable_commit import TERMINAL_COMMIT_TOKEN
from agent_py_agent.agent.gateway_parts.io import GatewayJsonReadReport
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.recovery import _terminal_gateway_request_payload
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.test_gateway_identity_trust import _server
from agent_py_agent.tests.test_gateway_result_requeue import _result


@pytest.mark.parametrize("channel", ["local", "feishu"])
@pytest.mark.parametrize("phase", ["queued", "archived", "closing"])
def test_wait_requires_both_dimensions(tmp_path, monkeypatch, channel, phase):
    server = _server(tmp_path)
    paths = server.paths
    path = (paths.inbox if phase == "queued" else paths.terminal) / "one.json"
    response = {"id": "one", "status": "done", "ok": True, "response": "已结束"}

    def publish(fields, pending=True):
        payload = {"id": "one", "kind": "ask", **fields}
        if phase != "queued":
            payload = _terminal_gateway_request_payload("one", payload, response)
            if pending:
                payload[TERMINAL_COMMIT_TOKEN] = "awaiting"
        kept_files.write(path, json.dumps(payload).encode())
        return _result(server, channel, "one")

    def busy(record, **options):
        assert record == path
        return GatewayJsonReadReport({}, transient=True)

    with kept_files.writable_process_scope(True):
        kept_files.enable_gateway_on_startup(paths.root)
        server.start()
        try:
            if phase != "closing":
                source = "read_json_snapshot" if phase == "queued" else "read_gateway_terminal_envelope_report"
                monkeypatch.setattr(http_handlers, source, busy)
            full = {"user_id": "alice", "metadata": {"channel": channel}}
            denial = publish(dict(full, user_id="bob"))
            assert denial[0] == 403
            status, body = publish(full)
            assert status == (202 if phase == "closing" else 503) and body["status"] == "waiting"
            legacy = {"user_id": "alice"}
            for fields in (legacy, dict(legacy, metadata={"channel": ""}),
                           {"metadata": {"user_id": "alice", "channel": channel}},
                           dict(legacy, metadata={"user_id": "other", "channel": channel})):
                assert publish(fields) == denial
            if phase == "closing":
                code, result = publish(legacy, pending=False)
                assert code == 200 and result["response"] == "已结束"
        finally:
            server.stop()


@pytest.mark.parametrize("channel", ["local", "feishu"])
def test_no_wait_for_incomplete_viewer(tmp_path, channel):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    path = paths.inbox / "one.json"
    permission = SimpleNamespace(can_access_all_users=True)
    with kept_files.writable_process_scope(True):
        kept_files.enable_gateway_on_startup(paths.root)
        for user, source in (("alice", None), ("alice", "unknown"), ("anonymous", channel), (" ", channel)):
            access = http_handlers._ResultAccessContext("one", user, permission, source)
            request = {"id": "one", "user_id": user, "metadata": {"channel": source or channel}}
            kept_files.write(path, json.dumps(request).encode())
            assert http_handlers._result_wait_access((path,), access) == http_handlers._FinishedRequestAccess.DENIED
