"""用本机代理与合成源站验证 web 工具的固定 IP 传输。"""

from __future__ import annotations

import base64
import json
import socket
import socketserver
import ssl
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from threading import Event, Thread

import pytest

from agent_py_agent.agent.common.cancellation import CancellationToken, bind_cancellation_token
from agent_py_agent.agent.contracts.gates.network_safety import (
    GatewayEndpointConfig,
    NetworkEgressPolicy,
)
from agent_py_agent.agent.tooling import web_fetch_runtime, web_search
from agent_py_agent.agent.tooling.web import WebFetchTool


@contextmanager
def _serve(handler):
    with socketserver.TCPServer(("127.0.0.1", 0), handler) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        worker.start()
        try:
            yield server.server_address
        finally:
            server.shutdown()
            worker.join()


@pytest.fixture
def transport(monkeypatch):
    dials, tunnels, origin_requests, sni, resolutions, client_sockets = [], [], [], [], [], []
    responses = {}
    connect_read, release_connect, proxy_eof = Event(), Event(), Event()
    proxy_options = {"hold_connect": False, "reject_connect": False}
    direct_dial = socket.create_connection
    approved_ip = "203.0.113.8"
    dummy_auth = "Basic " + base64.b64encode(b"fixture:local-only").decode("ascii")

    class Origin(BaseHTTPRequestHandler):
        def do_GET(self):
            host = self.headers["Host"]
            origin_requests.append((host, self.path, self.headers.get("Proxy-Authorization")))
            status, location, body = responses[host]
            self.send_response(status)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            if location:
                self.send_header("Location", location)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    class Proxy(socketserver.StreamRequestHandler):
        def handle(self):
            self.connection.settimeout(12)
            head = self.rfile.readline().decode("ascii").strip()
            headers = self._headers()
            tunnels.append((head, headers))
            connect_read.set()
            if proxy_options["hold_connect"]:
                assert release_connect.wait(12)
            if proxy_options["reject_connect"]:
                self.wfile.write(b"HTTP/1.1 407 Local fixture refusal\r\nContent-Length: 0\r\n\r\n")
                self._wait_for_close()
                return
            try:
                self.wfile.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                request = self.rfile.readline()
            except (BrokenPipeError, ConnectionResetError):
                proxy_eof.set()
                return
            if request:
                with direct_dial(origin_address, timeout=3) as origin:
                    origin.sendall(request + self._headers())
                    while chunk := origin.recv(4096):
                        self.wfile.write(chunk)
                self._wait_for_close()
            else:
                # 已读取 EOF，不再读取一次。并发关闭时 Darwin 可能随后返回 ECONNRESET。
                proxy_eof.set()

        def _wait_for_close(self):
            try:
                assert self.rfile.read(1) == b""
            except ConnectionResetError:
                pass
            proxy_eof.set()

        def _headers(self):
            lines = bytearray()
            while (line := self.rfile.readline()) not in {b"\r\n", b""}:
                lines.extend(line)
            return bytes(lines) + b"\r\n"

    class RecordingTLSSocket:
        def __init__(self, sock):
            self.sock = sock

        def do_handshake(self):
            pass

        def __getattr__(self, name):
            return getattr(self.sock, name)

    class RecordingTLS:
        verify_mode = ssl.CERT_REQUIRED
        check_hostname = True

        def wrap_socket(self, sock, *, server_hostname, do_handshake_on_connect=True):
            sni.append(server_hostname)
            return sock if do_handshake_on_connect else RecordingTLSSocket(sock)

    def pin(host):
        resolutions.append(host)
        return (approved_ip,)

    def dial(address, timeout, *_args, **_kwargs):
        dials.append(address)
        if address[0] == approved_ip:
            address = origin_address
        assert address in {origin_address, proxy_address}
        sock = direct_dial(address, timeout)
        client_sockets.append(sock)
        return sock

    for name in ("https_proxy", "HTTPS_PROXY", "http_proxy", "HTTP_PROXY", "no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    with _serve(Origin) as origin_address, _serve(Proxy) as proxy_address:
        monkeypatch.setenv("HTTPS_PROXY", f"http://fixture:local-only@127.0.0.1:{proxy_address[1]}")
        monkeypatch.setattr(socket, "create_connection", dial)
        monkeypatch.setattr(web_fetch_runtime.ssl, "create_default_context", RecordingTLS)
        monkeypatch.setattr(web_search, "_default_network_resolver", pin)
        yield {
            "dials": dials, "tunnels": tunnels, "origin_requests": origin_requests, "sni": sni,
            "resolutions": resolutions, "responses": responses, "pin": pin, "approved_ip": approved_ip,
            "proxy_address": proxy_address, "dummy_auth": dummy_auth, "client_sockets": client_sockets,
            "proxy_options": proxy_options, "connect_read": connect_read,
            "release_connect": release_connect, "proxy_eof": proxy_eof,
        }


@pytest.mark.parametrize(("provider_cls", "body"), [
    (web_search.BingHtmlProvider,
     b'<li class="b_algo"><h2><a href="https://result.example/">Result</a></h2></li>'),
    (web_search.DuckDuckGoHtmlProvider,
     b'<a class="result__a" href="https://result.example/">Result</a>'),
], ids=["bing", "duckduckgo"])
def test_restricted_search_routes_each_allowed_hop_through_c2(transport, provider_cls, body):
    host = provider_cls.endpoint[0]
    transport["responses"].update({
        host: (302, "https://next.example/landing", b""),
        "next.example": (200, "", body),
    })
    tool = web_search.WebSearchTool(timeout=5, providers=[provider_cls(timeout=5)])
    tool.network_egress_policy = NetworkEgressPolicy(
        "allowlist", allow=(f"{host}:443", "next.example:443"),
    )
    result = tool.execute({"query": "local fixture"})
    assert result.ok, result.output
    assert json.loads(result.output)["results"][0]["url"] == "https://result.example/"
    assert transport["dials"] == [transport["proxy_address"]] * 2
    assert transport["resolutions"] == [host, host, "next.example"]
    assert transport["sni"] == [host, "next.example"]
    assert [item[0] for item in transport["origin_requests"]] == [host, "next.example"]
    assert all(item[2] is None for item in transport["origin_requests"])
    for head, headers in transport["tunnels"]:
        assert head == f"CONNECT {transport['approved_ip']}:443 HTTP/1.1"
        assert f"Proxy-Authorization: {transport['dummy_auth']}\r\n".encode() in headers
    assert len(transport["tunnels"]) == 2
    assert all(sock.fileno() == -1 for sock in transport["client_sockets"])


@pytest.mark.parametrize("bypass", [False, True])
def test_web_fetch_http_routes_by_original_host(transport, monkeypatch, tmp_path, bypass):
    host = "fetch.example"
    if bypass:
        monkeypatch.setenv("NO_PROXY", host)
    transport["responses"][host] = (200, "", b"local fetch result")
    tool = WebFetchTool(
        max_chars=1000, timeout=5, artifact_root=tmp_path, resolver=transport["pin"],
        gateway_endpoint_config=GatewayEndpointConfig(configured_port=8420),
    )
    tool.network_egress_policy = NetworkEgressPolicy("allowlist", allow=(f"{host}:80",))
    result = tool.execute({"url": f"http://{host}/page", "format": "markdown"})
    assert result.ok, result.output
    assert "local fetch result" in result.output
    assert transport["origin_requests"] == [(host, "/page", None)]
    assert transport["dials"] == (
        [(transport["approved_ip"], 80)] if bypass else [transport["proxy_address"]]
    )
    assert [head for head, _headers in transport["tunnels"]] == (
        [] if bypass else [f"CONNECT {transport['approved_ip']}:80 HTTP/1.1"]
    )
    assert all(sock.fileno() == -1 for sock in transport["client_sockets"])


@pytest.mark.parametrize("interrupt", ["cancel", "deadline"])
def test_waiting_for_connect_never_sends_origin_request_after_interrupt(transport, tmp_path, interrupt):
    host = "fetch.example"
    transport["responses"][host] = (200, "", b"unused")
    transport["proxy_options"]["hold_connect"] = True
    token = CancellationToken()
    finished = Event()
    outcomes = []
    tool = WebFetchTool(
        max_chars=1000, timeout=10 if interrupt == "cancel" else 2,
        artifact_root=tmp_path, resolver=transport["pin"],
        gateway_endpoint_config=GatewayEndpointConfig(configured_port=8420),
    )
    tool.network_egress_policy = NetworkEgressPolicy("allowlist", allow=(f"{host}:80",))

    def fetch():
        try:
            with bind_cancellation_token(token):
                outcomes.append(tool.execute({"url": f"http://{host}/page"}))
        finally:
            finished.set()

    worker = Thread(target=fetch)
    worker.start()
    try:
        assert transport["connect_read"].wait(6)
        if interrupt == "cancel":
            token.cancel()
            # 代理仍扣住 CONNECT 回包时，取消应已结束请求并关闭客户端 TCP socket。
            assert finished.wait(6), "取消必须在代理发送 CONNECT 响应之前返回"
            assert all(sock.fileno() == -1 for sock in transport["client_sockets"])
        else:
            assert finished.wait(6)
    finally:
        transport["release_connect"].set()
        worker.join(12)
    assert not worker.is_alive()
    assert transport["proxy_eof"].wait(2)
    assert len(outcomes) == 1
    result = outcomes[0]
    assert (result.reported_error_code or result.error_code) == (
        "CANCELLED" if interrupt == "cancel" else "TOOL_TIMEOUT"
    )
    assert not transport["origin_requests"]
    assert all(sock.fileno() == -1 for sock in transport["client_sockets"])


def test_search_proxy_refusal_reports_c2_code_and_closes_without_origin_write(transport):
    provider = web_search.BingHtmlProvider(timeout=5)
    host = provider.endpoint[0]
    transport["responses"][host] = (200, "", b"unused")
    transport["proxy_options"]["reject_connect"] = True
    tool = web_search.WebSearchTool(timeout=5, providers=[provider])
    tool.network_egress_policy = NetworkEgressPolicy("allowlist", allow=(f"{host}:443",))
    result = tool.execute({"query": "local fixture"})
    assert not result.ok
    failure, = json.loads(result.output)["provider_failures"]
    assert failure["error"] == "EGRESS_UPSTREAM_PROXY_REFUSED"
    assert transport["dummy_auth"] not in result.output
    assert "Local fixture refusal" not in result.output
    assert transport["proxy_eof"].wait(2)
    assert not transport["origin_requests"]
    assert all(sock.fileno() == -1 for sock in transport["client_sockets"])
