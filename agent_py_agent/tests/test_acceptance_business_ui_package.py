"""包内 UI 的真实 HTTP 回归；隔离 home，不访问正式 Gateway 或模型。"""
from __future__ import annotations

import http.client
import json
import socket
from html.parser import HTMLParser
from importlib.resources import files
from types import SimpleNamespace
from urllib.parse import urljoin, urlsplit

import pytest

from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space.home_layout import home_paths

ASSETS = {
    "index.html": ("/client/business/ui", "text/html; charset=utf-8"),
    "app.js": ("/client/business/ui/app.js", "application/javascript; charset=utf-8"),
}
USER = "ui-package-alice"


class Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.meta = {}
        self.scripts = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "meta" and attrs.get("name"):
            self.meta[attrs["name"]] = attrs.get("content", "")
        if tag == "script" and attrs.get("src"):
            self.scripts.append(attrs["src"])


def asset_bytes(name):
    return files("agent_py_agent").joinpath("static", "business_space_ui", name).read_bytes()


@pytest.fixture
def ui_server(tmp_path, monkeypatch):
    root = tmp_path / "home"
    root.mkdir()
    for key in ("HOME", "USERPROFILE", "MY_AGENT_HOME"):
        monkeypatch.setenv(key, str(root))
    agent = SimpleNamespace(
        home_paths=home_paths(root),
        config=AgentConfig(model_backend="echo", my_agent_home=str(root)),
    )
    server = GatewayHTTPServer(
        0, gateway_paths_from_root(root / "gateway"),
        params=GatewayHTTPServerParams(agent=agent, bind_host="127.0.0.1"),
    )
    try:
        server.start()
        yield server
    finally:
        server.stop()


def exchange(server, method, path, *, authenticated=True, user=USER, headers=None, body=None):
    port = server.server.server_address[1]
    request_headers = {
        "Host": f"127.0.0.1:{port}", "Connection": "close",
        "X-User-Id": user, "X-Channel": "feishu",
    }
    if authenticated:
        request_headers["X-Gateway-Token"] = server._local_client_credential
    request_headers.update(headers or {})
    if method == "HEAD":
        # HTTPResponse 会隐藏 HEAD 正文，用原始 socket 防止空正文假阳性。
        request = f"HEAD {path} HTTP/1.1\r\n"
        request += "".join(f"{key}: {value}\r\n" for key, value in request_headers.items())
        with socket.create_connection(("127.0.0.1", port), timeout=5) as connection:
            connection.sendall((request + "\r\n").encode("ascii"))
            with connection.makefile("rb") as stream:
                status = int(stream.readline().split(b" ", 2)[1])
                response_headers = http.client.parse_headers(stream)
                return status, {k.lower(): v for k, v in response_headers.items()}, stream.read()
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request(method, path, body=body, headers=request_headers)
        response = connection.getresponse()
        return response.status, {k.lower(): v for k, v in response.getheaders()}, response.read()
    finally:
        connection.close()


def security_headers(headers, content_type):
    assert headers["content-type"] == content_type
    assert headers["content-security-policy"] == "default-src 'self'; style-src 'self' 'unsafe-inline'"
    assert headers["cache-control"] == "no-store"
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["connection"].lower() == "close"




@pytest.mark.parametrize("filename", ASSETS)
def test_native_head_matches_get_without_wire_body(ui_server, filename):
    path, content_type = ASSETS[filename]
    status, headers, body = exchange(ui_server, "HEAD", path + "?v=1")
    assert status == 200
    assert body == b""
    security_headers(headers, content_type)
    get_status, get_headers, get_body = exchange(ui_server, "GET", path + "?v=1")
    assert get_status == 200
    assert headers["content-length"] == str(len(get_body))
    for name in ("content-type", "content-length", "content-security-policy", "cache-control", "x-content-type-options"):
        assert headers[name] == get_headers[name]










@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "OPTIONS"])
def test_other_methods_not_added(ui_server, method):
    for path, _ in ASSETS.values():
        status, _, _ = exchange(ui_server, method, path)
        assert status == (404 if method == "POST" else 501)
