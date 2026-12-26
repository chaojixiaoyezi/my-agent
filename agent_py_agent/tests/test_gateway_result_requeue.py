"""查询过程中被领取又原号退回，不能让渠道误以为没权限或不存在。"""
import http.client
import json

import pytest

from agent_py_agent.agent.gateway_parts import http_handlers
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.test_gateway_identity_trust import _TOKEN, _server


def _result(server, channel, key):
    conn = http.client.HTTPConnection("127.0.0.1", server.port)
    try:
        conn.request("GET", "/result/" + key, headers={
            "X-Gateway-Token": _TOKEN, "X-Channel": channel, "X-User-Id": "alice",
        })
        response = conn.getresponse()
        return response.status, json.loads(response.read())
    finally:
        conn.close()


@pytest.mark.parametrize("channel", ["feishu", "local"])
@pytest.mark.parametrize("return_early", [True, False])
def test_requeued_during_result(tmp_path, monkeypatch, channel, return_early):
    server = _server(tmp_path)
    paths = server.paths
    queued, running = paths.inbox / "one.json", paths.processing / "one.json"
    read = http_handlers.read_json_snapshot

    def move_between_reads(path, *, context):
        if path == queued:
            kept_files.move(queued, running)
            result = read(path, context=context)
            if return_early:
                kept_files.move(running, queued)
            return result
        if path == running:
            kept_files.move(running, queued)
        return read(path, context=context)

    with kept_files.writable_process_scope(True):
        kept_files.enable_gateway_on_startup(paths.root)
        for key, user in (("one", "alice"), ("other", "bob")):
            request = {"id": key, "kind": "ask", "user_id": user, "metadata": {"channel": channel}}
            kept_files.write(paths.inbox / f"{key}.json", json.dumps(request).encode())
        server.start()
        try:
            with monkeypatch.context() as patch:
                patch.setattr(http_handlers, "read_json_snapshot", move_between_reads)
                status, body = _result(server, channel, "one")
            assert status == 503 and body["status"] == "waiting", body
            assert body["error_code"] == "GATEWAY_LOCK_BUSY"
            assert _result(server, channel, "one")[1]["status"] == "queued"
            assert _result(server, channel, "other")[0] == 403
            assert _result(server, channel, "missing")[0] == 404
        finally:
            server.stop()
