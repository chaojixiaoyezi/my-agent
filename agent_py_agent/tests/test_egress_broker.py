"""Layer 3 宿主出站代理与命名空间转发器：真实 socket，不连外网。

覆盖：
- CONNECT 与绝对形式 HTTP/1.1 放行到固定 IP；拒绝返回 403 + 原因码头 + 中文下一步；
- macOS TCP 路由令牌（407）、畸形请求（400）、路由级并发上限（503）；
- 只解析一次 DNS 并连接固定 IP；串联上游代理时向上游 CONNECT 固定 IP；
- Linux UDS 路由每条独占 0700 子目录、关闭即清理；监听死亡后下一次取路由监督重建；
- 出站规划：不收窄 → 原样；坏记录 / 平台不支持 / 代理关闭 → 断网 + unavailable:<原因>；
- 转发器：命令经命名空间回环 → UDS → 代理出网，注入代理环境、清 ALL_PROXY；命令结束转发子进程随之退出；
- 每条隧道一条结构化审计日志。
"""

from __future__ import annotations

import base64
import http.server
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from agent_py_agent.agent.attempt import egress_broker
from agent_py_agent.agent.attempt.egress_broker import (
    EgressBroker,
    plan_sandbox_egress,
    upstream_proxy_from_environment,
)
from agent_py_agent.agent.contracts.gates.network_safety import NetworkEgressPolicy


class _Hello(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - http.server 回调名
        body = f"hello {self.path}".encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        return


@pytest.fixture
def origin():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Hello)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()


@pytest.fixture
def socket_root():
    # macOS AF_UNIX 路径上限 104 字节：pytest tmp_path 太长，改用 /private/tmp 下的短目录。
    root = Path(tempfile.mkdtemp(prefix="egress-t-", dir="/private/tmp" if sys.platform == "darwin" else None))
    yield root
    shutil.rmtree(root, ignore_errors=True)


def _broker(socket_root=None, **kwargs):
    kwargs.setdefault("resolver", lambda host: {"allowed.test": ("127.0.0.1",), "lan.test": ("10.1.2.3",)}[host])
    kwargs.setdefault("gateway_endpoint", lambda: ((), "not_applicable"))
    kwargs.setdefault("local_address_probe", lambda _value: None)
    return EgressBroker(upstream=kwargs.pop("upstream", None), socket_root=socket_root, **kwargs)


def _allow(*entries, mode="allowlist"):
    return NetworkEgressPolicy(mode, tuple(entries), (), (), "explicit")


def _auth(route):
    return "Proxy-Authorization: Basic " + base64.b64encode(f"egress:{route.token}".encode()).decode() + "\r\n"


def _exchange(address, payload, *, family=socket.AF_INET, follow=b"", pause=0.0, late=b""):
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.settimeout(10)
    sock.connect(address)
    # 迟发：代理已回复后才到的字节，若代理已直接关闭会触发 RST 吞掉回复；验证延迟关闭后客户端仍能读到完整回复。
    time.sleep(pause)
    sock.sendall(payload)
    if late:
        time.sleep(pause)
        sock.sendall(late)
    data = b""
    sent_follow = False
    while True:
        try:
            chunk = sock.recv(65536)
        except TimeoutError:
            break
        if not chunk:
            break
        data += chunk
        if follow and not sent_follow and data.startswith(b"HTTP/1.1 200") and b"\r\n\r\n" in data:
            sock.sendall(follow)
            sent_follow = True
    sock.close()
    return data


_GET = b"GET /t HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n"


def test_connect_and_absolute_form_reach_pinned_destination(origin):
    broker = _broker()
    try:
        route = broker.route_for(_allow(f"127.0.0.1:{origin}"), owner_id="u1", kind="tcp")
        tunnel = _exchange(("127.0.0.1", route.port),
                           f"CONNECT 127.0.0.1:{origin} HTTP/1.1\r\n{_auth(route)}\r\n".encode(), follow=_GET)
        assert tunnel.startswith(b"HTTP/1.1 200 Connection Established") and tunnel.endswith(b"hello /t")
        absolute = _exchange(("127.0.0.1", route.port),
                             f"GET http://allowed.test:{origin}/abs?q=1 HTTP/1.1\r\nHost: allowed.test\r\n"
                             f"{_auth(route)}\r\n".encode())
        assert absolute.split(b"\r\n")[0].endswith(b"200 OK") and absolute.endswith(b"hello /abs?q=1")
        snapshot = broker.snapshot()
        assert snapshot["allowed_total"] == 2 and snapshot["state"] == "running" and "token" not in json.dumps(snapshot)
    finally:
        broker.close()


def test_denials_are_specific_403s(origin):
    broker = _broker()
    try:
        route = broker.route_for(_allow(f"127.0.0.1:{origin}"), owner_id="u1", kind="tcp")
        other = socket.socket()
        other.bind(("127.0.0.1", 0))
        denied = _exchange(("127.0.0.1", route.port),
                           f"CONNECT 127.0.0.1:{other.getsockname()[1]} HTTP/1.1\r\n{_auth(route)}\r\n".encode())
        other.close()
        head, _sep, body = denied.partition(b"\r\n\r\n")
        assert head.startswith(b"HTTP/1.1 403 my-agent egress denied: EGRESS_NOT_ALLOWLISTED")
        assert b"X-My-Agent-Egress: EGRESS_NOT_ALLOWLISTED" in head
        text = body.decode()
        assert "mode=allowlist" in text and "下一步" in text and "network.egress.allow" in text
        metadata = _exchange(("127.0.0.1", route.port), f"CONNECT 169.254.169.254:80 HTTP/1.1\r\n{_auth(route)}\r\n".encode())
        assert b"EGRESS_METADATA_BLOCKED" in metadata.split(b"\r\n")[0]
        public_only = broker.route_for(_allow(mode="public_only"), owner_id="u2", kind="tcp")
        for target in (f"127.0.0.1:{origin}", "10.1.2.3:5432", "lan.test:80"):
            reply = _exchange(("127.0.0.1", public_only.port), f"CONNECT {target} HTTP/1.1\r\n{_auth(public_only)}\r\n".encode())
            assert b"403" in reply.split(b"\r\n")[0] and b"EGRESS_PRIVATE_BLOCKED" in reply, (target, reply[:200])
    finally:
        broker.close()


def test_gateway_port_is_blocked_even_when_allowlisted(origin):
    broker = _broker(gateway_endpoint=lambda: ((origin,), "known"))
    try:
        route = broker.route_for(_allow(f"127.0.0.1:{origin}"), owner_id="u1", kind="tcp")
        reply = _exchange(("127.0.0.1", route.port), f"CONNECT 127.0.0.1:{origin} HTTP/1.1\r\n{_auth(route)}\r\n".encode())
        assert b"EGRESS_GATEWAY_PORT_BLOCKED" in reply.split(b"\r\n")[0]
    finally:
        broker.close()


def test_tcp_route_requires_token_and_rejects_malformed(origin):
    broker = _broker()
    try:
        route = broker.route_for(_allow(f"127.0.0.1:{origin}"), owner_id="u1", kind="tcp")
        missing = _exchange(("127.0.0.1", route.port), f"CONNECT 127.0.0.1:{origin} HTTP/1.1\r\n\r\n".encode())
        assert missing.startswith(b"HTTP/1.1 407") and b"Proxy-Authenticate" in missing
        wrong = _exchange(("127.0.0.1", route.port), (f"CONNECT 127.0.0.1:{origin} HTTP/1.1\r\nProxy-Authorization: Basic "
                                                     + base64.b64encode(b"egress:nope").decode() + "\r\n\r\n").encode())
        assert wrong.startswith(b"HTTP/1.1 407")
        for bad in (b"BREW /pot HTTP/1.1\r\n\r\n", f"GET https://x/ HTTP/1.1\r\n{_auth(route)}\r\n".encode(),
                    f"CONNECT nohostport HTTP/1.1\r\n{_auth(route)}\r\n".encode()):
            reply = _exchange(("127.0.0.1", route.port), bad)
            assert reply.startswith(b"HTTP/1.1 400") or reply.startswith(b"HTTP/1.1 407"), reply[:120]
    finally:
        broker.close()


def test_route_concurrency_cap_returns_503(origin):
    broker = _broker(route_max_tunnels=1)
    try:
        route = broker.route_for(_allow(f"127.0.0.1:{origin}"), owner_id="u1", kind="tcp")
        holder = socket.create_connection(("127.0.0.1", route.port))  # 占住唯一槽：不发请求头
        time.sleep(0.3)
        busy = _exchange(("127.0.0.1", route.port), f"CONNECT 127.0.0.1:{origin} HTTP/1.1\r\n{_auth(route)}\r\n".encode(),
                         pause=0.3)
        holder.close()
        assert busy.startswith(b"HTTP/1.1 503") and b"EGRESS_BROKER_BUSY" in busy
    finally:
        broker.close()


# 请求体在 403 之后才到：代理若已直接关闭，内核回 RST、客户端读不到 403；延迟关闭后能完整读到原因码。
def test_deny_reply_survives_unread_request_body(origin):
    broker = _broker()
    try:
        route = broker.route_for(_allow(f"127.0.0.1:{origin}"), owner_id="u1", kind="tcp")
        body = b"x" * 32768
        head = (f"POST http://127.0.0.1:1/blocked HTTP/1.1\r\nHost: 127.0.0.1:1\r\n{_auth(route)}"
                f"Content-Length: {len(body)}\r\n\r\n").encode()
        reply = _exchange(("127.0.0.1", route.port), head, pause=0.3, late=body)
        assert reply.startswith(b"HTTP/1.1 403") and b"EGRESS_NOT_ALLOWLISTED" in reply
    finally:
        broker.close()


def test_single_resolution_and_pinned_upstream_chaining(origin):
    calls = []

    def resolver(host):
        calls.append(host)
        return ("127.0.0.1",)

    seen = []
    upstream = socket.socket()
    upstream.bind(("127.0.0.1", 0))
    upstream.listen(4)

    def serve_upstream():
        conn, _ = upstream.accept()
        head = b""
        while b"\r\n\r\n" not in head and (chunk := conn.recv(4096)):
            head += chunk
        seen.append(head.split(b"\r\n")[0].decode())
        target = socket.create_connection(("127.0.0.1", origin))
        conn.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
        conn.settimeout(5)
        request = b""
        while b"\r\n\r\n" not in request and (chunk := conn.recv(65536)):
            request += chunk
        target.sendall(request)
        # 源站分两次写头和正文，负载下单次 recv 可能只拿到头；读到 EOF（请求带 Connection: close）。
        while chunk := target.recv(65536):
            conn.sendall(chunk)
        target.close()
        conn.close()

    threading.Thread(target=serve_upstream, daemon=True).start()
    broker = _broker(resolver=resolver,
                     upstream=egress_broker.UpstreamProxy("127.0.0.1", upstream.getsockname()[1]))
    try:
        route = broker.route_for(_allow(f"127.0.0.1:{origin}", f"svc.test:{origin}"), owner_id="u1", kind="tcp")
        reply = _exchange(("127.0.0.1", route.port), f"CONNECT svc.test:{origin} HTTP/1.1\r\n{_auth(route)}\r\n".encode(),
                          follow=_GET)
        assert reply.startswith(b"HTTP/1.1 200") and reply.endswith(b"hello /t")
        assert calls == ["svc.test"]  # 只解析一次
        assert seen == [f"CONNECT 127.0.0.1:{origin} HTTP/1.1"]  # 向上游只发固定 IP
    finally:
        broker.close()
        upstream.close()


def test_upstream_proxy_from_environment():
    parsed = upstream_proxy_from_environment({"HTTPS_PROXY": "http://user:p%40ss@proxy.local:3128"})
    assert parsed.host == "proxy.local" and parsed.port == 3128
    assert base64.b64decode(parsed.authorization.split()[1]) == b"user:p@ss"
    assert upstream_proxy_from_environment({"HTTPS_PROXY": "socks5://x:1"}) is None
    assert upstream_proxy_from_environment({}) is None


def test_uds_route_private_directory_cleanup_and_supervised_restart(origin, socket_root):
    broker = _broker(socket_root)
    try:
        policy = _allow(f"127.0.0.1:{origin}")
        first = broker.route_for(policy, owner_id="u1", kind="uds")
        other = broker.route_for(_allow(mode="public_only"), owner_id="u2", kind="uds")
        first_dir = Path(first.socket_path).parent
        assert first_dir.parent == socket_root and first_dir != Path(other.socket_path).parent
        assert (os.stat(first_dir).st_mode & 0o777) == 0o700 and first.token == ""
        reply = _exchange(first.socket_path, f"CONNECT 127.0.0.1:{origin} HTTP/1.1\r\n\r\n".encode(),
                          family=socket.AF_UNIX, follow=_GET)
        assert reply.endswith(b"hello /t")
        assert broker.route_for(policy, owner_id="u1", kind="uds") == first  # 同 owner×策略复用
        os.unlink(first.socket_path)  # 模拟 socket 被删：下一次取路由须重建
        rebuilt = broker.route_for(policy, owner_id="u1", kind="uds")
        assert os.path.exists(rebuilt.socket_path) and broker.snapshot()["listener_restarts_total"] == 1
    finally:
        broker.close()
    assert not any(socket_root.iterdir())


def test_plan_outcomes(origin):
    broker = _broker()
    try:
        assert plan_sandbox_egress(None, network_access=True, broker=broker) == egress_broker.SandboxEgressPlan(True)
        assert plan_sandbox_egress({"mode": "open"}, network_access=True, broker=broker).route is None
        assert plan_sandbox_egress({"mode": "public_only"}, network_access=False, broker=broker).network_access is False
        invalid = plan_sandbox_egress({"mode": "bogus"}, network_access=True, broker=broker)
        assert (invalid.network_access, invalid.fact_text) == (False, "egress=unavailable:EGRESS_POLICY_INVALID")
        other = plan_sandbox_egress({"mode": "public_only"}, network_access=True, platform_name="Windows", broker=broker)
        assert other.fact == "unavailable:EGRESS_PLATFORM_UNSUPPORTED"
        routed = plan_sandbox_egress({"mode": "allowlist", "allow": [f"127.0.0.1:{origin}"], "owner_id": "u1"},
                                     network_access=True, platform_name="Darwin", broker=broker)
        assert routed.network_access and routed.route.kind == "tcp" and routed.fact_text == "egress=allowlist"
    finally:
        broker.close()
    closed = plan_sandbox_egress({"mode": "public_only"}, network_access=True, platform_name="Darwin", broker=broker)
    assert (closed.network_access, closed.fact) == (False, "unavailable:EGRESS_BROKER_CLOSED")
    assert egress_broker.egress_status()["last_unavailable"] == "unavailable:EGRESS_BROKER_CLOSED"


def test_audit_log_line_per_tunnel(origin, caplog):
    broker = _broker()
    try:
        route = broker.route_for(_allow(f"127.0.0.1:{origin}"), owner_id="u-audit", kind="tcp")
        with caplog.at_level(logging.INFO, logger="agent_py_agent.egress"):
            _exchange(("127.0.0.1", route.port), f"CONNECT 10.9.9.9:22 HTTP/1.1\r\n{_auth(route)}\r\n".encode())
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not any("egress_tunnel" in r.message for r in caplog.records):
                time.sleep(0.05)
    finally:
        broker.close()
    lines = [json.loads(r.message.split(" ", 1)[1]) for r in caplog.records if r.message.startswith("egress_tunnel ")]
    assert lines and lines[0]["decision"] == "deny" and lines[0]["code"] == "EGRESS_NOT_ALLOWLISTED"
    assert lines[0]["owner_id"] == "u-audit" and "token" not in json.dumps(lines[0])


@pytest.mark.skipif(not hasattr(os, "fork"), reason="转发器依赖 fork")
def test_forwarder_routes_command_through_broker_and_exits_with_it(origin, socket_root):
    from agent_py_agent.agent.attempt import egress_forwarder

    broker = _broker(socket_root)
    try:
        route = broker.route_for(_allow(f"127.0.0.1:{origin}"), owner_id="u1", kind="uds")
        client = (
            "import json,os,subprocess,urllib.request,urllib.error\n"
            "kids=[l.split() for l in subprocess.run(['ps','-A','-o','pid=,ppid='],capture_output=True,text=True)"
            ".stdout.splitlines()]\n"
            "out={'children':[int(p) for p,pp in kids if int(pp)==os.getpid()],"
            "'proxy':os.environ['HTTP_PROXY'].startswith('http://127.0.0.1:'),"
            "'no_proxy':os.environ.get('NO_PROXY'),'all_proxy':'ALL_PROXY' in os.environ,"
            "'node':os.environ.get('NODE_USE_ENV_PROXY')}\n"
            "op=urllib.request.build_opener(urllib.request.ProxyHandler({'http':os.environ['HTTP_PROXY']}))\n"
            f"out['ok']=op.open('http://allowed.test:{origin}/fwd',timeout=10).read().decode()\n"
            "try:\n    op.open('http://lan.test:5432/x',timeout=10)\nexcept urllib.error.HTTPError as e:\n"
            "    out['denied']=[e.code,e.headers.get('X-My-Agent-Egress')]\n"
            "print(json.dumps(out))\n")
        completed = subprocess.run(
            [sys.executable, "-I", "-S", "-B", egress_forwarder.__file__, "--uds", route.socket_path,
             "--max-tunnels", str(route.max_tunnels), "--", sys.executable, "-c", client],
            capture_output=True, text=True, timeout=60, env={**os.environ, "ALL_PROXY": "socks5://203.0.113.1:1"})
        assert completed.returncode == 0, completed.stderr
        out = json.loads(completed.stdout)
        assert out["proxy"] and out["no_proxy"] == "localhost,127.0.0.1,::1" and not out["all_proxy"] and out["node"] == "1"
        assert out["ok"] == "hello /fwd" and out["denied"] == [403, "EGRESS_NOT_ALLOWLISTED"]
        deadline = time.monotonic() + 5
        alive = set(out["children"])
        while alive and time.monotonic() < deadline:
            for pid in list(alive):
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    alive.discard(pid)
            time.sleep(0.1)
        assert not alive, f"转发子进程未随命令退出: {alive}"
    finally:
        broker.close()


def test_forwarder_usage_and_exec_failure(socket_root):
    from agent_py_agent.agent.attempt import egress_forwarder

    assert egress_forwarder.main(["--uds"]) == 2
    missing = subprocess.run([sys.executable, "-I", "-S", "-B", egress_forwarder.__file__, "--uds",
                              str(socket_root / "x.sock"), "--", str(socket_root / "no-such-binary")],
                             capture_output=True, text=True, timeout=30)
    assert missing.returncode == 127 and "cannot execute" in missing.stderr
