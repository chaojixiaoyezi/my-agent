"""真实工具入口、沙箱和本机合成 HTTP 服务。"""
import json

import pytest

from agent_py_agent.tests import test_space_shared_credential_pool as pool
from agent_py_agent.tests.test_network_egress_policy import _write_permissions
from agent_py_agent.tests.test_web_fetch_ssrf import server as _server

server = _server


@pytest.mark.parametrize("kind", ["main", "user"])
def test_owner_web_pin(tmp_path, server, kind):
    space = pool._space(tmp_path, kind)
    agent = space.agent
    web = agent.tools.tools["web_fetch"]
    loop = f"http://127.0.0.1:{server.server_port}"
    assert web._resolve_pin("http://10.12.34.56").ip == "10.12.34.56"
    assert web._resolve_pin("http://169.254.169.254").error
    assert web._resolve_pin("http://127.0.0.1:8420").error
    assert bool(web._resolve_pin(loop).ip) == (kind == "main")
    if kind == "user":
        _write_permissions(agent.home_paths, {"enabled": True, "egress": {"mode": "public_only"}})
        assert web._resolve_pin("http://10.12.34.56").error
        assert web._resolve_pin("http://127.0.0.1:81").error
        return
    result = pool._tool(space, "web_fetch", {"url": loop + "/page"})
    assert result.ok, result.output
    assert server.request_paths == ["/page"]


def test_grant_before_dispatch(tmp_path, server):
    space = pool._space(tmp_path, "user")
    _write_permissions(space.agent.home_paths, {"enabled": True, "egress": {
        "mode": "allowlist", "allow": [f"127.0.0.1:{server.server_port}"]}})
    result = pool._tool(space, "web_fetch", {"url": f"http://127.0.0.1:{server.server_port}/page"})
    assert result.ok, result.output
    assert server.request_paths == ["/page"]
