"""Open Issue #195: 永久基线阻断、L1 SOCKS5 出站代理与 L2 Linux netns/nftables 后端综合测试。

全部使用中性网络与系统工程术语，仅使用本地回环与注入桩，不连外网、不碰生产 ~/.my-agent。
"""

from __future__ import annotations

import contextlib
import errno
import http.server
import ipaddress
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.attempt import egress_broker, egress_forwarder, netns_egress
from agent_py_agent.agent.attempt.egress_audit import EgressAuditStore
from agent_py_agent.agent.attempt.egress_broker import (
    EgressBroker,
    EgressRoute,
    UpstreamProxy,
    egress_status,
    plan_sandbox_egress,
)
from agent_py_agent.agent.attempt.netns_egress import (
    NetnsEgressConfig,
    NetnsEgressError,
    NetnsEgressManager,
    NetnsEgressReadiness,
    NetnsTopology,
    acquire_netns_subnet_lease,
    allocate_netns_topology,
    default_netns_manager,
    netns_status,
    plan_netns_egress,
    plan_owner_netns_egress,
    probe_netns_egress_readiness,
    render_host_nftables_policy,
    render_netns_nftables_policy,
)
from agent_py_agent.agent.attempt.sandbox import (
    AttemptExecutionSandbox,
    AttemptSandboxSpec,
    SandboxUnavailableError,
)
from agent_py_agent.agent.contracts.gates.network_safety import (
    DEFAULT_PROTECTED_GATEWAY_PORT,
    PERMANENT_BLOCKED_HOSTS,
    PERMANENT_BLOCKED_NETWORKS,
    NetworkEgressInvalid,
    NetworkEgressPolicy,
    always_blocked_host,
    egress_decision,
    validate_network_egress,
)
from agent_py_agent.agent.gateway_parts.network_egress_admin import update_owner_network
from agent_py_agent.agent.plugin_sandbox import (
    PLUGIN_OWNER_NETWORK_DISABLED_MODE,
    plugin_egress_plan,
    plugin_egress_spec,
)
from agent_py_agent.agent.tooling import sandbox as linux_sandbox
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_policy import read_owner_network_permissions
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home

IS_MACOS = sys.platform == "darwin"


class _EchoHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - http.server callback
        body = f"socks-ok:{self.path}".encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        return


@pytest.fixture
def origin():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _EchoHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()


@pytest.fixture
def socket_root():
    root = Path(tempfile.mkdtemp(prefix="iss195-", dir="/private/tmp" if IS_MACOS else None))
    yield root
    shutil.rmtree(root, ignore_errors=True)


class _UpstreamRelay:
    """本地测试用上游 CONNECT 中继：把经非回环校验目标转发到本机回环 origin。"""

    def __init__(self, origin_port: int):
        self.origin_port = origin_port
        self.seen: list[str] = []
        self._sock = socket.socket()
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(16)
        self.port = self._sock.getsockname()[1]
        self._closed = threading.Event()
        self._cond = threading.Condition()
        self._active = 0
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._closed.is_set():
            try:
                conn, _ = self._sock.accept()
            except OSError:
                break
            with self._cond:
                self._active += 1
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def wait_idle(self, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        with self._cond:
            while self._active > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(timeout=remaining)

    def _handle(self, conn: socket.socket) -> None:
        target = None
        try:
            conn.settimeout(10)
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                head += chunk
            self.seen.append(head.split(b"\r\n")[0].decode("latin1"))
            target = socket.create_connection(("127.0.0.1", self.origin_port), timeout=10)
            conn.sendall(b"HTTP/1.1 200 OK\r\n\r\n")

            def _pump(src: socket.socket, dst: socket.socket) -> None:
                try:
                    while data := src.recv(4096):
                        dst.sendall(data)
                except OSError:
                    pass
                with contextlib.suppress(OSError):
                    dst.shutdown(socket.SHUT_WR)

            t1 = threading.Thread(target=_pump, args=(conn, target), daemon=True)
            t2 = threading.Thread(target=_pump, args=(target, conn), daemon=True)
            t1.start()
            t2.start()
            t1.join(timeout=10)
            t2.join(timeout=10)
        except OSError:
            pass
        finally:
            if target is not None:
                with contextlib.suppress(OSError):
                    target.close()
            with contextlib.suppress(OSError):
                conn.close()
            with self._cond:
                self._active -= 1
                if self._active <= 0:
                    self._cond.notify_all()

    def close(self) -> None:
        self._closed.set()
        with contextlib.suppress(OSError):
            self._sock.close()
        self._thread.join(timeout=2)

    def __enter__(self) -> _UpstreamRelay:
        return self

    def __exit__(self, _exc_type: object = None, _exc_val: object = None, _exc_tb: object = None) -> None:
        self.close()


def _broker(socket_root=None, **kwargs):
    kwargs.setdefault(
        "resolver",
        lambda host: {
            "allowed.test": ("198.51.100.10",),
            "public.test": ("93.184.216.34",),
            "lan.test": ("10.1.2.3",),
            "loopback.rebind.test": ("127.0.0.1",),
            "v6loopback.rebind.test": ("::1",),
            "meta.rebind.test": ("169.254.169.254",),
            "ali.rebind.test": ("100.100.100.200",),
            "v6meta.rebind.test": ("fd00:ec2::254",),
            "v6link.rebind.test": ("fe80::1",),
        }[host],
    )
    kwargs.setdefault("gateway_endpoint", lambda: ((), "not_applicable"))
    kwargs.setdefault("local_address_probe", lambda _value: None)
    return EgressBroker(upstream=kwargs.pop("upstream", None), socket_root=socket_root, **kwargs)


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    buf = bytearray()
    while len(buf) < size:
        chunk = sock.recv(size - len(buf))
        if not chunk:
            raise EOFError(f"unexpected EOF after {len(buf)}/{size} bytes")
        buf.extend(chunk)
    return bytes(buf)


def _socks5_connect(
    address,
    *,
    family: int = socket.AF_INET,
    host: str,
    port: int,
    atyp: int = 0x03,
    token: str | None = None,
    username: str = "egress",
    cmd: int = 0x01,
    chunked_bytes: bool = False,
    pipelined: bytes = b"",
) -> tuple[int, socket.socket]:
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.settimeout(10)
    sock.connect(address)

    methods = bytes([0x02]) if token is not None else bytes([0x00])
    greeting = bytes([0x05, len(methods)]) + methods
    if chunked_bytes:
        for idx in range(len(greeting)):
            sock.sendall(greeting[idx : idx + 1])
            time.sleep(0.002)
    else:
        sock.sendall(greeting)

    choice = _recv_exact(sock, 2)
    if choice[0] != 0x05 or choice[1] == 0xFF:
        return choice[1], sock

    if choice[1] == 0x02:
        user_b = username.encode("utf-8")
        pass_b = (token or "").encode("utf-8")
        auth_pkt = bytes([0x01, len(user_b)]) + user_b + bytes([len(pass_b)]) + pass_b
        sock.sendall(auth_pkt)
        auth_resp = _recv_exact(sock, 2)
        if auth_resp != b"\x01\x00":
            return 0xFF, sock

    if atyp == 0x01:
        addr_part = socket.inet_pton(socket.AF_INET, host)
    elif atyp == 0x04:
        addr_part = socket.inet_pton(socket.AF_INET6, host)
    elif atyp == 0x03:
        host_b = host.encode("ascii")
        addr_part = bytes([len(host_b)]) + host_b
    else:
        addr_part = b"\x00\x00\x00\x00"

    req = bytes([0x05, cmd, 0x00, atyp]) + addr_part + struct.pack("!H", port) + pipelined
    if chunked_bytes:
        for idx in range(len(req)):
            sock.sendall(req[idx : idx + 1])
            time.sleep(0.002)
    else:
        sock.sendall(req)

    head = _recv_exact(sock, 4)
    rep_atyp = head[3]
    if rep_atyp == 0x01:
        _recv_exact(sock, 6)
    elif rep_atyp == 0x04:
        _recv_exact(sock, 18)
    elif rep_atyp == 0x03:
        dlen = _recv_exact(sock, 1)[0]
        _recv_exact(sock, dlen + 2)
    return head[1], sock


# ----------------------------------------------------------------- 1. 永久基线阻断


@pytest.mark.parametrize(
    ("host", "port", "expected_code"),
    [
        ("169.254.169.254", 80, "EGRESS_METADATA_BLOCKED"),
        ("169.254.0.1", 443, "EGRESS_METADATA_BLOCKED"),
        ("::ffff:169.254.169.254", 80, "EGRESS_METADATA_BLOCKED"),
        ("0251.0376.0251.0376", 80, "EGRESS_METADATA_BLOCKED"),
        ("0xa9fea9fe", 80, "EGRESS_METADATA_BLOCKED"),
        ("fe80::1", 80, "EGRESS_METADATA_BLOCKED"),
        ("fe80::1%eth0", 80, "EGRESS_METADATA_BLOCKED"),
        ("100.100.100.200", 80, "EGRESS_METADATA_BLOCKED"),
        ("fd00:ec2::254", 80, "EGRESS_METADATA_BLOCKED"),
        ("metadata.google.internal", 80, "EGRESS_METADATA_BLOCKED"),
        ("sub.metadata.google.internal", 80, "EGRESS_METADATA_BLOCKED"),
        ("metadata.goog", 80, "EGRESS_METADATA_BLOCKED"),
        ("sub.metadata.goog", 80, "EGRESS_METADATA_BLOCKED"),
        ("127.0.0.1", DEFAULT_PROTECTED_GATEWAY_PORT, "EGRESS_GATEWAY_PORT_BLOCKED"),
        ("::1", DEFAULT_PROTECTED_GATEWAY_PORT, "EGRESS_GATEWAY_PORT_BLOCKED"),
        ("0x7f000001", DEFAULT_PROTECTED_GATEWAY_PORT, "EGRESS_GATEWAY_PORT_BLOCKED"),
        ("0177.0.0.1", DEFAULT_PROTECTED_GATEWAY_PORT, "EGRESS_GATEWAY_PORT_BLOCKED"),
        ("127.0.0.1", 9421, "EGRESS_GATEWAY_PORT_BLOCKED"),
    ],
)
def test_permanent_baseline_blocks_under_open_and_allow(host, port, expected_code):
    assert "metadata.google.internal" in PERMANENT_BLOCKED_HOSTS
    assert "metadata.goog" in PERMANENT_BLOCKED_HOSTS
    assert len(PERMANENT_BLOCKED_NETWORKS) == 5
    supernet_allow = NetworkEgressPolicy(
        "open",
        allow=("169.254.0.0/15", "100.100.0.0/16", "fe80::/8", "fd00:ec2::/64", "127.0.0.1:8420", "127.0.0.1:9421"),
    )
    decision = egress_decision(
        host,
        port,
        supernet_allow,
        gateway_ports=(9421,),
        gateway_port_state="known",
        local_address_probe=lambda _ip: False,
    )
    assert not decision.allowed
    assert decision.code == expected_code


@pytest.mark.parametrize(
    "bad_allow",
    [
        "169.254.0.0/16",
        "169.254.169.254",
        "::ffff:169.254.0.0/112",
        "fe80::/10",
        "fe80::1",
        "100.100.100.200/32",
        "fd00:ec2::254/128",
        "metadata.google.internal",
        "sub.metadata.google.internal",
        "*.metadata.google.internal",
        "metadata.goog",
        "sub.metadata.goog",
        "*.metadata.goog",
    ],
)
def test_validate_network_egress_rejects_baseline_in_allow(bad_allow):
    assert always_blocked_host(bad_allow.lstrip("*.")) or "/" in bad_allow
    with pytest.raises(NetworkEgressInvalid):
        validate_network_egress({"mode": "allowlist", "allow": [bad_allow]})


# ----------------------------------------------------------------- 2. L1 SOCKS5 出站代理


def test_socks5_tcp_auth_atyp_allow_deny_and_audit(origin, tmp_path):
    paths = ensure_my_agent_home(tmp_path / "home")
    owner = ensure_owner_home(paths.root, OwnerIdentity.provider_user("feishu", "ou_alice"))
    snap, _ = read_owner_network_permissions(paths.root, owner.owner_id)
    allow_entries = [
        f"198.51.100.10:{origin}",
        f"allowed.test:{origin}",
        f"[2001:db8::10]:{origin}",
        f"127.0.0.1:{origin}",
        f"[::1]:{origin}",
        f"localhost:{origin}",
    ]
    update_owner_network(
        paths.root,
        {
            "owner_id": owner.owner_id,
            "expected_sha256": snap.digest,
            "enabled": True,
            "egress": {
                "mode": "allowlist",
                "allow": allow_entries,
                "deny": ["10.1.2.3"],
                "denied_ports": [25],
            },
        },
        actor_owner_id="local/main",
    )
    with _UpstreamRelay(origin) as relay:
        broker = _broker(upstream=UpstreamProxy("127.0.0.1", relay.port))
        try:
            policy = NetworkEgressPolicy(
                "allowlist",
                allow=tuple(allow_entries),
                deny=("10.1.2.3",),
                denied_ports=(25,),
                source="explicit",
            )
            # N4：HTTP/默认 egress_decision(block_loopback=False) 保留既有向后兼容行为
            assert egress_decision("127.0.0.1", origin, policy, gateway_ports=()).allowed

            lease = broker.acquire_route(policy, owner_id=owner.owner_id, kind="tcp", host_root=paths.root)
            route = lease.route
            addr = ("127.0.0.1", route.port)

            # 未提供 0x02 认证方法 -> 拒绝
            rep, sock = _socks5_connect(addr, host="198.51.100.10", port=origin, atyp=0x01, token=None)
            sock.close()
            assert rep == 0xFF

            # 错误令牌 -> 认证失败
            rep, sock = _socks5_connect(addr, host="198.51.100.10", port=origin, atyp=0x01, token="wrong-token")
            sock.close()
            assert rep == 0xFF

            # ATYP=1 非回环 IPv4 放行 + 管线化 HTTP 请求
            req = b"GET /v4 HTTP/1.1\r\nHost: 198.51.100.10\r\nConnection: close\r\n\r\n"
            rep, sock = _socks5_connect(
                addr, host="198.51.100.10", port=origin, atyp=0x01, token=route.token, pipelined=req,
            )
            assert rep == 0x00
            data = b""
            while chunk := sock.recv(4096):
                data += chunk
            sock.close()
            assert data.endswith(b"socks-ok:/v4")

            # ATYP=3 域名（分段 1 字节发送）+ 固定非回环 IP 拨号
            rep, sock = _socks5_connect(
                addr, host="allowed.test", port=origin, atyp=0x03, token=route.token, chunked_bytes=True,
            )
            assert rep == 0x00
            sock.sendall(b"GET /domain HTTP/1.1\r\nHost: allowed.test\r\nConnection: close\r\n\r\n")
            data = b""
            while chunk := sock.recv(4096):
                data += chunk
            sock.close()
            assert data.endswith(b"socks-ok:/domain")

            # ATYP=4 非回环 IPv6 放行 + 未授权端口拒绝
            rep, sock = _socks5_connect(addr, host="2001:db8::10", port=origin, atyp=0x04, token=route.token)
            assert rep == 0x00
            sock.sendall(b"GET /v6 HTTP/1.1\r\nHost: [2001:db8::10]\r\nConnection: close\r\n\r\n")
            data = b""
            while chunk := sock.recv(4096):
                data += chunk
            sock.close()
            assert data.endswith(b"socks-ok:/v6")

            rep, sock = _socks5_connect(addr, host="2001:db8::10", port=origin + 1, atyp=0x04, token=route.token)
            sock.close()
            assert rep == 0x02

            # N4：即便 allowlist/open 显式放行，SOCKS5 对回环/localhost/未指定地址一律永久阻断
            for lb_host, atyp in (
                ("127.0.0.1", 0x01),
                ("127.0.0.2", 0x01),
                ("0.0.0.0", 0x01),
                ("::1", 0x04),
                ("::", 0x04),
                ("localhost", 0x03),
                ("api.localhost", 0x03),
                ("loopback.rebind.test", 0x03),
                ("v6loopback.rebind.test", 0x03),
            ):
                rep, sock = _socks5_connect(addr, host=lb_host, port=origin, atyp=atyp, token=route.token)
                sock.close()
                assert rep == 0x02, (lb_host, rep)

            # 永久基线地址通过 SOCKS5 被拒绝 (REP=0x02)
            for bad_host, atyp in (
                ("169.254.169.254", 0x01),
                ("100.100.100.200", 0x01),
                ("fe80::1", 0x04),
                ("fd00:ec2::254", 0x04),
                ("metadata.google.internal", 0x03),
                ("meta.rebind.test", 0x03),
            ):
                rep, sock = _socks5_connect(addr, host=bad_host, port=80, atyp=atyp, token=route.token)
                sock.close()
                assert rep == 0x02, (bad_host, rep)

            # Gateway 默认受保护端口 8420 被拒绝
            rep, sock = _socks5_connect(addr, host="198.51.100.10", port=DEFAULT_PROTECTED_GATEWAY_PORT, atyp=0x01, token=route.token)
            sock.close()
            assert rep == 0x02

            # 不支持的命令 (UDP ASSOCIATE 0x03) -> REP=0x07
            rep, sock = _socks5_connect(addr, host="198.51.100.10", port=origin, atyp=0x01, token=route.token, cmd=0x03)
            sock.close()
            assert rep == 0x07

            # 不支持的地址类型 -> REP=0x08
            rep, sock = _socks5_connect(addr, host="198.51.100.10", port=origin, atyp=0x09, token=route.token)
            sock.close()
            assert rep == 0x08

            # mode="open" 下回环地址仍被永久阻断
            open_route = broker.route_for(NetworkEgressPolicy("open", source="explicit"), owner_id=owner.owner_id, kind="tcp")
            for lb_host, atyp in (("127.0.0.1", 0x01), ("::1", 0x04), ("localhost", 0x03)):
                rep, sock = _socks5_connect(("127.0.0.1", open_route.port), host=lb_host, port=origin, atyp=atyp, token=open_route.token)
                sock.close()
                assert rep == 0x02

            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and broker.snapshot()["active_sockets"] != 0:
                time.sleep(0.02)
            snap = broker.snapshot()
            assert snap["socks5_tunnels_total"] >= 18
            assert snap["allowed_total"] == 3
            assert snap["active_sockets"] == 0

            entries = EgressAuditStore(paths.root).page(owner_id=owner.owner_id)["entries"]
            assert any(entry.get("protocol") == "socks5" and entry["decision"] == "allow" for entry in entries)
            assert any(
                entry.get("protocol") == "socks5" and entry["decision"] == "deny" and entry["code"] == "EGRESS_METADATA_BLOCKED"
                for entry in entries
            )
            assert any(
                entry.get("protocol") == "socks5" and entry["decision"] == "deny" and entry["code"] == "EGRESS_LOOPBACK_BLOCKED"
                for entry in entries
            )
            lease.release()
        finally:
            broker.close()


def test_socks5_upstream_proxy_chaining_and_error_mapping(origin):
    seen: list[str] = []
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
        req = b""
        while b"\r\n\r\n" not in req and (chunk := conn.recv(4096)):
            req += chunk
        target.sendall(req)
        while chunk := target.recv(4096):
            conn.sendall(chunk)
        target.close()
        conn.close()

    threading.Thread(target=serve_upstream, daemon=True).start()
    calls: list[str] = []

    def resolver(host: str):
        calls.append(host)
        return ("198.51.100.20",)

    broker = _broker(
        resolver=resolver,
        upstream=UpstreamProxy("127.0.0.1", upstream.getsockname()[1]),
    )
    try:
        route = broker.route_for(
            NetworkEgressPolicy("allowlist", (f"198.51.100.20:{origin}", f"svc.test:{origin}"), (), (), "explicit"),
            owner_id="u1",
            kind="tcp",
        )
        rep, sock = _socks5_connect(("127.0.0.1", route.port), host="svc.test", port=origin, atyp=0x03, token=route.token)
        assert rep == 0x00
        sock.sendall(b"GET /chained HTTP/1.1\r\nHost: svc.test\r\nConnection: close\r\n\r\n")
        body = b""
        while chunk := sock.recv(4096):
            body += chunk
        sock.close()
        assert body.endswith(b"socks-ok:/chained")
        assert calls == ["svc.test"]
        assert seen == [f"CONNECT 198.51.100.20:{origin} HTTP/1.1"]
    finally:
        broker.close()
        upstream.close()


def test_socks5_fd_and_socket_zero_leak_under_close(origin):
    with _UpstreamRelay(origin) as relay:
        broker = _broker(upstream=UpstreamProxy("127.0.0.1", relay.port))
        baseline_fds = None
        try:
            route = broker.route_for(
                NetworkEgressPolicy("allowlist", (f"198.51.100.10:{origin}",), (), (), "explicit"),
                owner_id="u-leak",
                kind="tcp",
            )
            # 先预热一次完整生命周期，记录稳定态 FD 基线，再连续打多条异常/正常隧道验证零泄漏
            rep0, tunnel0 = _socks5_connect(("127.0.0.1", route.port), host="198.51.100.10", port=origin, atyp=0x01, token=route.token)
            assert rep0 == 0x00
            tunnel0.close()
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and broker.snapshot()["tunnels_total"] < 1:
                time.sleep(0.02)
            relay.wait_idle(timeout=5.0)
            baseline_fds = len(os.listdir("/dev/fd"))

            for _ in range(4):
                sock = socket.create_connection(("127.0.0.1", route.port), timeout=5)
                sock.sendall(b"\x05\x01")
                sock.close()

            rep, tunnel = _socks5_connect(("127.0.0.1", route.port), host="198.51.100.10", port=origin, atyp=0x01, token=route.token)
            assert rep == 0x00
            broker.close()
            tunnel.close()
        finally:
            broker.close()

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and (
            broker.snapshot()["active_sockets"] != 0 or broker.snapshot()["tunnels_total"] < 6
        ):
            time.sleep(0.02)
        relay.wait_idle(timeout=5.0)
        assert broker.snapshot()["active_sockets"] == 0
        assert len(os.listdir("/dev/fd")) <= baseline_fds


@pytest.mark.skipif(not hasattr(os, "fork"), reason="forwarder requires fork")
def test_forwarder_socks5_propagates_all_proxy_and_tunnels_over_uds(origin, socket_root):
    with _UpstreamRelay(origin) as relay:
        broker = _broker(socket_root, upstream=UpstreamProxy("127.0.0.1", relay.port))
        try:
            route = broker.route_for(
                NetworkEgressPolicy("allowlist", (f"198.51.100.10:{origin}", f"allowed.test:{origin}"), (), (), "explicit"),
                owner_id="u-fwd-socks5",
                kind="uds",
            )
            assert "socks5" in route.protocols
            assert route.socks5_proxy_url().startswith("socks5h://127.0.0.1:")

            client = (
                "import json,os,socket,struct,urllib.parse\n"
                "all_p=os.environ.get('ALL_PROXY','')\n"
                "all_l=os.environ.get('all_proxy','')\n"
                "port=urllib.parse.urlsplit(all_p).port\n"
                "s=socket.create_connection(('127.0.0.1',port),timeout=10)\n"
                "s.sendall(b'\\x05\\x01\\x00')\n"
                "assert s.recv(2)==b'\\x05\\x00'\n"
                "host=b'allowed.test'\n"
                f"s.sendall(b'\\x05\\x01\\x00\\x03'+bytes([len(host)])+host+struct.pack('!H',{origin}))\n"
                "rep=s.recv(10)\n"
                "assert rep[1]==0\n"
                "s.sendall(b'GET /fwd-s5 HTTP/1.1\\r\\nHost: allowed.test\\r\\nConnection: close\\r\\n\\r\\n')\n"
                "resp=b''\n"
                "while c:=s.recv(4096): resp+=c\n"
                "s.close()\n"
                "print(json.dumps({'all_proxy':all_p,'all_proxy_lower':all_l,'resp':resp.decode()}))\n"
            )
            completed = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-S",
                    "-B",
                    egress_forwarder.__file__,
                    "--uds",
                    route.socket_path,
                    "--socks5",
                    "--",
                    sys.executable,
                    "-c",
                    client,
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert completed.returncode == 0, completed.stderr
            out = json.loads(completed.stdout)
            assert out["all_proxy"].startswith("socks5h://127.0.0.1:")
            assert out["all_proxy_lower"] == out["all_proxy"]
            assert out["resp"].endswith("socks-ok:/fwd-s5")
        finally:
            broker.close()


def test_sandbox_env_and_argv_propagation_for_socks5(tmp_path, monkeypatch):
    monkeypatch.setattr(linux_sandbox, "_proc_mount_args", lambda: ["--dir", "/proc"])
    broker = _broker()
    try:
        tcp_plan = plan_sandbox_egress(
            {"mode": "public_only", "owner_id": "u-mac"},
            network_access=True,
            platform_name="Darwin",
            broker=broker,
        )
        assert tcp_plan.route is not None
        assert tcp_plan.route.socks5_proxy_url() == f"socks5h://egress:{tcp_plan.route.token}@127.0.0.1:{tcp_plan.route.port}"
        spec = AttemptSandboxSpec(
            attempt_view=tmp_path,
            staging_root=tmp_path,
            shared_workspace=tmp_path,
            owner_home=tmp_path,
            macos_sandbox_exec="/usr/bin/sandbox-exec",
            egress_route=tcp_plan.route,
        )
        mac_argv = AttemptExecutionSandbox(spec)._macos_argv(["/bin/echo", "ok"])
        cmd = mac_argv[mac_argv.index("--") + 1 :]
        assert f"ALL_PROXY={tcp_plan.route.socks5_proxy_url()}" in cmd
        assert f"all_proxy={tcp_plan.route.socks5_proxy_url()}" in cmd
        assert f"HTTP_PROXY={tcp_plan.route.proxy_url()}" in cmd
        tcp_plan.release()
    finally:
        broker.close()

    # Linux UDS 路由注入 --socks5
    uds_route = EgressRoute(
        "uds",
        "uds-s5",
        "u-lin",
        "public_only",
        socket_path=str(tmp_path / "egress.sock"),
        protocols=("http", "socks5"),
    )
    linux_spec = AttemptSandboxSpec(
        attempt_view=tmp_path,
        staging_root=tmp_path,
        shared_workspace=tmp_path,
        owner_home=tmp_path,
        bwrap_path="/fake/bwrap",
        egress_route=uds_route,
    )
    linux_argv = AttemptExecutionSandbox(linux_spec)._linux_argv(["/bin/true"])
    assert "--socks5" in linux_argv


@pytest.mark.skipif(not IS_MACOS, reason="macOS Seatbelt live test")
@pytest.mark.sandbox_capability("nested_sandbox_exec")
def test_live_seatbelt_socks5_roundtrip(origin):
    root = Path(tempfile.mkdtemp(prefix="iss195-sb-", dir="/private/tmp")).resolve()
    with _UpstreamRelay(origin) as relay:
        broker = _broker(upstream=UpstreamProxy("127.0.0.1", relay.port))
        try:
            plan = plan_sandbox_egress(
                {"mode": "allowlist", "allow": [f"198.51.100.10:{origin}", f"127.0.0.1:{origin}"], "owner_id": "u-sb-s5"},
                network_access=True,
                platform_name="Darwin",
                broker=broker,
            )
            sb = AttemptExecutionSandbox(
                AttemptSandboxSpec(
                    attempt_view=root,
                    staging_root=root,
                    shared_workspace=root,
                    owner_home=root,
                    network_access=plan.network_access,
                    egress_route=plan.route,
                )
            )
            if not sb.probe().ready:
                pytest.skip("sandbox-exec unavailable")
            script = (
                "import json,os,socket,struct,urllib.parse\n"
                "u=urllib.parse.urlsplit(os.environ['ALL_PROXY'])\n"
                "def call(host,port):\n"
                "  s=socket.create_connection((u.hostname,u.port),timeout=10)\n"
                "  s.sendall(b'\\x05\\x01\\x02')\n"
                "  assert s.recv(2)==b'\\x05\\x02'\n"
                "  ub,pb=u.username.encode(),u.password.encode()\n"
                "  s.sendall(bytes([1,len(ub)])+ub+bytes([len(pb)])+pb)\n"
                "  assert s.recv(2)==b'\\x01\\x00'\n"
                "  hb=host.encode('ascii')\n"
                "  s.sendall(b'\\x05\\x01\\x00\\x03'+bytes([len(hb)])+hb+struct.pack('!H',port))\n"
                "  rep=s.recv(10)[1]\n"
                "  body=''\n"
                "  if rep==0:\n"
                "    s.sendall(b'GET /sb-s5 HTTP/1.1\\r\\nHost: x\\r\\nConnection: close\\r\\n\\r\\n')\n"
                "    chunks=b''\n"
                "    while c:=s.recv(4096): chunks+=c\n"
                "    body=chunks.decode()\n"
                "  s.close()\n"
                "  return rep,body\n"
                f"ok_rep,ok_body=call('198.51.100.10',{origin})\n"
                f"deny_rep,_=call('198.51.100.10',{origin + 1})\n"
                f"lb_rep,_=call('127.0.0.1',{origin})\n"
                "meta_rep,_=call('169.254.169.254',80)\n"
                "direct=None\n"
                "try:\n"
                f"  socket.create_connection(('127.0.0.1',{origin}),timeout=2).close()\n"
                "except OSError as e:\n"
                "  direct=e.errno\n"
                "print(json.dumps({'ok_rep':ok_rep,'ok_body':ok_body,'deny_rep':deny_rep,'lb_rep':lb_rep,'meta_rep':meta_rep,'direct':direct}))\n"
            )
            res = sb.run([sys.executable, "-c", script], timeout=60)
            assert res.returncode == 0, res.stderr
            out = json.loads(res.stdout.strip().splitlines()[-1])
            assert out["ok_rep"] == 0 and out["ok_body"].endswith("socks-ok:/sb-s5")
            assert out["deny_rep"] == 0x02 and out["lb_rep"] == 0x02 and out["meta_rep"] == 0x02
            assert out["direct"] == errno.EPERM
            plan.release()
        finally:
            broker.close()
            shutil.rmtree(root, ignore_errors=True)


# ----------------------------------------------------------------- 3. L2 Linux netns + veth + nftables


def test_netns_readiness_probe_fail_closed_on_macos_and_unprivileged():
    mac = probe_netns_egress_readiness(platform_name="Darwin")
    assert not mac.ready and mac.code == "NETNS_NOT_LINUX"

    no_ip = probe_netns_egress_readiness(platform_name="Linux", ip_path="")
    assert not no_ip.ready and no_ip.code == "NETNS_IPROUTE2_MISSING"

    no_nft = probe_netns_egress_readiness(platform_name="Linux", ip_path="/sbin/ip", nft_path="")
    assert not no_nft.ready and no_nft.code == "NETNS_NFTABLES_MISSING"

    unpriv = probe_netns_egress_readiness(
        platform_name="Linux",
        ip_path="/sbin/ip",
        nft_path="/sbin/nft",
        euid=1000,
        cap_eff_hex="0000000000000000",
    )
    assert not unpriv.ready and unpriv.code == "NETNS_CAP_NET_ADMIN_REQUIRED"

    bad_probe = probe_netns_egress_readiness(
        platform_name="Linux",
        ip_path="/sbin/ip",
        nft_path="/sbin/nft",
        euid=1000,
        cap_eff_hex="0000000000001000",
        runner=lambda argv, **_kw: subprocess.CompletedProcess(argv, 1, "", "err"),
    )
    assert not bad_probe.ready and bad_probe.code == "NETNS_PROBE_FAILED"

    ready = probe_netns_egress_readiness(
        platform_name="Linux",
        ip_path="/sbin/ip",
        nft_path="/sbin/nft",
        euid=1000,
        cap_eff_hex="0000000000001000",
        runner=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "ok", ""),
    )
    assert ready.ready and ready.code == "NETNS_READY"


def test_netns_nftables_rendering_determinism_baseline_and_default_deny_inbound():
    cfg = NetnsEgressConfig()
    topo = allocate_netns_topology(slot_index=7, token="abcd1234ef56", config=cfg)
    assert len(topo.veth_host) <= 15 and len(topo.veth_ns) <= 15
    assert topo.veth_host != topo.veth_ns
    assert not any(
        ipaddress.ip_address(topo.host_ipv4) in net or ipaddress.ip_address(topo.ns_ipv4) in net
        for net in PERMANENT_BLOCKED_NETWORKS
        if net.version == 4
    )

    # 即使构造含基线地址的合成策略或 mode=open，nftables 仍将基线 drop 置于最前且过滤基线 allow
    synthetic_open = NetworkEgressPolicy(
        mode="open",
        allow=("169.254.169.254", "fe80::1", "100.100.100.200", "fd00:ec2::254", "127.0.0.1:8420", "10.9.0.0/16:443"),
        deny=("198.51.100.0/24:8080",),
        denied_ports=(22, 25),
        source="explicit",
    )
    plan_a = plan_netns_egress(synthetic_open, gateway_ports=(9444,), config=cfg, topology=topo)
    plan_b = plan_netns_egress(synthetic_open, gateway_ports=(9444,), config=cfg, topology=topo)
    assert plan_a.netns_nftables_policy == plan_b.netns_nftables_policy
    assert plan_a.host_nftables_policy == plan_b.host_nftables_policy

    ns_nft = render_netns_nftables_policy(plan_a)
    host_nft = render_host_nftables_policy(plan_a)

    # 严格 default-deny inbound，仅放行 lo 与 ct state established,related
    assert "type filter hook input priority filter; policy drop;" in ns_nft
    assert "ct state established,related accept" in ns_nft
    assert f'oifname "{topo.veth_host}" ct state established,related accept' in host_nft
    assert f'oifname "{topo.veth_host}" counter drop comment' in host_nft

    # 永久基线规则必须在 allow/open accept 之前出现（verdict 在 comment 之前）
    accept_pos = ns_nft.index("ip daddr 10.9.0.0/16 tcp dport 443 counter accept comment")
    assert 'counter accept comment "myagent:allow:EGRESS_ALLOWLISTED:10.9.0.0/16:443"' in ns_nft
    for needle in (
        "ip daddr 169.254.0.0/16 counter drop comment",
        "ip6 daddr ::ffff:169.254.0.0/112 counter drop comment",
        "ip6 daddr fe80::/10 counter drop comment",
        "ip daddr 100.100.100.200/32 counter drop comment",
        "ip6 daddr fd00:ec2::254/128 counter drop comment",
        "ip daddr 127.0.0.0/8 counter drop comment",
        "ip6 daddr ::1/128 counter drop comment",
        "ip6 daddr ::ffff:127.0.0.0/104 counter drop comment",
        f"tcp dport {{ {DEFAULT_PROTECTED_GATEWAY_PORT}, 9444 }} counter drop comment",
        "tcp dport { 22, 25 } counter drop comment",
        "ip daddr 198.51.100.0/24 tcp dport 8080 counter drop comment",
    ):
        assert needle in ns_nft
        assert ns_nft.index(needle) < accept_pos

    # 过滤后的 allow 不应包含任何基线地址
    assert "EGRESS_ALLOWLISTED:169.254" not in ns_nft
    assert "EGRESS_ALLOWLISTED:100.100.100.200" not in ns_nft
    assert "EGRESS_ALLOWLISTED:fd00:ec2::254" not in ns_nft
    assert "EGRESS_ALLOWLISTED:127.0.0.1" not in ns_nft


def test_netns_allowlist_and_public_only_and_unresolved_deny_fail_closed():
    topo = allocate_netns_topology(slot_index=2, token="demo0002")
    allowlist = NetworkEgressPolicy(
        mode="allowlist",
        allow=("api.example.com:443", "93.184.216.34:80"),
        source="explicit",
    )
    p_allow = plan_netns_egress(
        allowlist,
        resolved_ips_by_host={"api.example.com": ("93.184.216.35",)},
        topology=topo,
    )
    assert p_allow.network_access
    assert "type filter hook output priority filter; policy drop;" in p_allow.netns_nftables_policy
    assert "ip daddr 93.184.216.35/32 tcp dport 443 counter accept comment" in p_allow.netns_nftables_policy
    assert "ip daddr 93.184.216.34/32 tcp dport 80 counter accept comment" in p_allow.netns_nftables_policy

    pub = plan_netns_egress(NetworkEgressPolicy(mode="public_only", source="explicit"), topology=topo)
    assert "ip daddr 10.0.0.0/8 counter drop comment" in pub.netns_nftables_policy
    assert "ip6 daddr fc00::/7 counter drop comment" in pub.netns_nftables_policy

    # open/public_only 下若有无法解析的域名 deny，必须 fail-closed
    unresolved_deny = plan_netns_egress(
        NetworkEgressPolicy(mode="public_only", deny=("blocked.unresolved.test",), source="explicit"),
        topology=topo,
    )
    assert not unresolved_deny.network_access
    assert unresolved_deny.code == "EGRESS_UNRESOLVED_DENY_RULE"
    assert unresolved_deny.unresolved_deny_rules == ("blocked.unresolved.test",)


def test_netns_permissions_json_and_admin_policy_compatibility(tmp_path):
    paths = ensure_my_agent_home(tmp_path / "home")
    owner = ensure_owner_home(paths.root, OwnerIdentity.provider_user("feishu", "ou_netns"))
    snapshot, _ = read_owner_network_permissions(paths.root, owner.owner_id)
    update_owner_network(
        paths.root,
        {
            "owner_id": owner.owner_id,
            "expected_sha256": snapshot.digest,
            "enabled": True,
            "egress": {"mode": "allowlist", "allow": ["93.184.216.34:443"], "denied_ports": [25]},
        },
        actor_owner_id="local/main",
    )
    plan = plan_owner_netns_egress(paths.root, owner.owner_id)
    assert plan.network_access and plan.mode == "allowlist"
    assert "ip daddr 93.184.216.34/32 tcp dport 443 counter accept comment" in plan.netns_nftables_policy
    assert "tcp dport { 25 } counter drop comment" in plan.netns_nftables_policy

    snap2, _ = read_owner_network_permissions(paths.root, owner.owner_id)
    update_owner_network(
        paths.root,
        {"owner_id": owner.owner_id, "expected_sha256": snap2.digest, "enabled": False, "egress": None},
        actor_owner_id="local/main",
    )
    disabled_plan = plan_owner_netns_egress(paths.root, owner.owner_id)
    assert not disabled_plan.network_access and disabled_plan.code == "NETWORK_DISABLED"


def test_netns_manager_provision_rollback_and_bounded_teardown():
    commands: list[list[str]] = []

    def ok_runner(argv: list[str], *, input_text: str | None = None, timeout: float = 5.0):
        commands.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "", "")

    ready = NetnsEgressReadiness(True, "NETNS_READY", "ok", ip_path="/sbin/ip", nft_path="/sbin/nft")
    topo = allocate_netns_topology(slot_index=5, token="roll0005")
    plan = plan_netns_egress(
        NetworkEgressPolicy("allowlist", ("93.184.216.34:443",), (), (), "explicit"),
        topology=topo,
    )
    mgr = NetnsEgressManager(runner=ok_runner, readiness_probe=lambda: ready)
    with mgr.provision(plan) as handle:
        assert mgr.active_count() == 1
        assert handle.command_prefix() == ["/sbin/ip", "netns", "exec", topo.netns_name]
    assert mgr.active_count() == 0
    # 幂等回收不重复执行删除命令
    second_report = handle.teardown()
    assert second_report.ok
    assert ["/sbin/nft", "delete", "table", "inet", topo.host_table_name] in commands
    assert ["/sbin/ip", "link", "del", topo.veth_host] in commands
    assert ["/sbin/ip", "netns", "del", topo.netns_name] in commands

    # 注入第 7 步失败，确认已创建的 veth 与 netns 立即回滚回收
    seen_fail: list[list[str]] = []

    def fail_on_ns_nft(argv: list[str], *, input_text: str | None = None, timeout: float = 5.0):
        seen_fail.append(list(argv))
        if argv[-2:] == ["-f", "-"]:
            return subprocess.CompletedProcess(argv, 1, "", "nft syntax failure")
        return subprocess.CompletedProcess(argv, 0, "", "")

    mgr_fail = NetnsEgressManager(runner=fail_on_ns_nft, readiness_probe=lambda: ready)
    with pytest.raises(NetnsEgressError, match="NETNS_PROVISION_FAILED"):
        mgr_fail.provision(plan)
    assert mgr_fail.active_count() == 0
    assert ["/sbin/ip", "link", "del", topo.veth_host] in seen_fail
    assert ["/sbin/ip", "netns", "del", topo.netns_name] in seen_fail


@pytest.fixture
def sandbox_with_netns_plan(tmp_path):
    plan = plan_netns_egress(NetworkEgressPolicy("public_only", source="explicit"))
    return AttemptSandboxSpec(
        attempt_view=tmp_path,
        staging_root=tmp_path,
        shared_workspace=tmp_path,
        owner_home=tmp_path,
        macos_sandbox_exec="/usr/bin/sandbox-exec",
        bwrap_path="/fake/bwrap",
        netns_egress_plan=plan,
    )


def test_sandbox_with_netns_plan_reports_baseline_unavailable_first(sandbox_with_netns_plan):
    from agent_py_agent.agent.tooling.sandbox import SandboxReadiness

    sandbox = AttemptExecutionSandbox(sandbox_with_netns_plan)
    sandbox._platform = "Darwin"
    sandbox._ready = SandboxReadiness(False, "SEATBELT_NOT_FOUND", "baseline fixture")
    with pytest.raises(SandboxUnavailableError, match="SEATBELT_NOT_FOUND"):
        sandbox.require_ready()


def test_sandbox_with_netns_plan_fails_closed_when_unavailable_without_affecting_l1(
    sandbox_with_netns_plan, monkeypatch,
):
    from agent_py_agent.agent.attempt import netns_egress
    from agent_py_agent.agent.tooling import sandbox as linux_sandbox

    spec_l2 = sandbox_with_netns_plan
    plan = spec_l2.netns_egress_plan
    sb_l2 = AttemptExecutionSandbox(spec_l2)
    sb_l2._platform = "Darwin"
    sb_l2._ready = linux_sandbox.SandboxReadiness(True, "SANDBOX_READY", "ok")
    with pytest.raises(SandboxUnavailableError, match="NETNS_NOT_LINUX"):
        sb_l2.require_ready()

    # L1 未设置 netns_egress_plan 时保持原有行为不变
    spec_l1 = replace(spec_l2, netns_egress_plan=None)
    assert AttemptExecutionSandbox(spec_l1).spec.netns_egress_plan is None

    # 模拟 Linux 就绪：确认 _linux_argv 包装 ip netns exec 并把 bwrap --share-net 放入同一命名空间
    monkeypatch.setattr(linux_sandbox, "_proc_mount_args", lambda: ["--dir", "/proc"])
    monkeypatch.setattr(
        netns_egress,
        "probe_netns_egress_readiness",
        lambda **_kw: NetnsEgressReadiness(True, "NETNS_READY", "ok", ip_path="/sbin/ip", nft_path="/sbin/nft"),
    )
    sb_lin = AttemptExecutionSandbox(spec_l2)
    sb_lin._platform = "Linux"
    sb_lin._ready = linux_sandbox.SandboxReadiness(True, "SANDBOX_READY", "ok")
    argv = sb_lin._linux_argv(["/bin/true"])
    assert argv[:4] == ["/sbin/ip", "netns", "exec", plan.topology.netns_name]
    assert "--share-net" in argv and "--unshare-net" not in argv
    assert sb_lin.gateway_isolation_fact() == "not_applicable"
    sb_lin_gw = AttemptExecutionSandbox(replace(spec_l2, deny_gateway_ports=(8420,)))
    sb_lin_gw._platform = "Linux"
    assert sb_lin_gw.gateway_isolation_fact() == "applied"



# ----------------------------------------------------------------- 4. N1–N5 回归测试


def test_n1_netns_config_from_environment_and_egress_status_surface(tmp_path, monkeypatch):
    cfg = NetnsEgressConfig.from_environment(
        {
            "MY_AGENT_NETNS_VETH_POOL": "10.210.0.0/24",
            "MY_AGENT_NETNS_VETH_V6_POOL": "fd42:210::/48",
            "MY_AGENT_NETNS_TABLE": "custom_egress_tbl",
            "MY_AGENT_NETNS_TIMEOUT_SECONDS": "3.5",
            "MY_AGENT_NETNS_IPV6": "false",
            "MY_AGENT_NETNS_GATEWAY_DROP_MODE": "local_only",
            "MY_AGENT_NETNS_LEASE_DIR": str(tmp_path / "leases"),
            "MY_AGENT_NETNS_AUDIT_MAX_EVENTS": "64",
        }
    )
    assert cfg.veth_ipv4_pool == "10.210.0.0/24"
    assert cfg.veth_ipv6_pool == "fd42:210::/48"
    assert cfg.table_name == "custom_egress_tbl"
    assert cfg.command_timeout_seconds == 3.5
    assert cfg.ipv6_enabled is False
    assert cfg.gateway_port_drop_mode == "local_only"
    assert cfg.lease_dir == str(tmp_path / "leases")
    assert cfg.audit_flush_max_events == 64

    ready = NetnsEgressReadiness(True, "NETNS_READY", "ok", ip_path="/sbin/ip", nft_path="/sbin/nft")
    mgr = NetnsEgressManager(
        config=NetnsEgressConfig(lease_dir=str(tmp_path / "mgr-leases")),
        runner=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "", ""),
        readiness_probe=lambda: ready,
        host_addrs_probe=lambda: "",
    )
    monkeypatch.setattr(netns_egress, "_DEFAULT_NETNS_MANAGER", mgr)
    monkeypatch.setattr(netns_egress, "probe_netns_egress_readiness", lambda **_kw: ready)

    ns_st = netns_status()
    assert ns_st["ready"] is True and ns_st["active_handles"] == 0 and ns_st["pending_teardown"] == 0

    full_st = egress_status()
    assert "netns" in full_st
    assert full_st["netns"]["ready"] is True
    assert full_st["netns"]["code"] == "NETNS_READY"


def test_n1_plan_sandbox_egress_l2_netns_and_fail_closed_no_downgrade(monkeypatch):
    ready = NetnsEgressReadiness(True, "NETNS_READY", "ok", ip_path="/sbin/ip", nft_path="/sbin/nft")
    monkeypatch.setattr(netns_egress, "probe_netns_egress_readiness", lambda **_kw: ready)

    broker = _broker()
    try:
        plan_l2 = plan_sandbox_egress(
            {
                "mode": "allowlist",
                "allow": ["93.184.216.34:443"],
                "owner_id": "u-l2",
                "egress_enforcement": "netns",
            },
            network_access=True,
            platform_name="Linux",
            broker=broker,
        )
        assert plan_l2.network_access is True
        assert plan_l2.netns_plan is not None
        assert plan_l2.fact.startswith("netns:")
        assert plan_l2.route is None
        plan_l2.release()

        monkeypatch.setenv("MY_AGENT_EGRESS_LAYER", "netns")
        unready = NetnsEgressReadiness(False, "NETNS_NOT_LINUX", "requires Linux")
        monkeypatch.setattr(netns_egress, "probe_netns_egress_readiness", lambda **_kw: unready)
        plan_fail = plan_sandbox_egress(
            {"mode": "public_only", "owner_id": "u-l2-fail"},
            network_access=True,
            platform_name="Darwin",
            broker=broker,
        )
        assert plan_fail.network_access is False
        assert plan_fail.netns_plan is None
        assert plan_fail.route is None
        assert plan_fail.fact == "unavailable:NETNS_NOT_LINUX"
    finally:
        broker.close()


def test_n1_shell_pty_and_plugin_sandbox_l2_netns_wiring(tmp_path, monkeypatch):
    from agent_py_agent.agent.tooling import pty_sessions, shell
    from agent_py_agent.agent.tooling.background_process_launch import (
        BackgroundLaunchError,
        HostedBackgroundProcess,
    )
    from agent_py_agent.agent.tooling.process_registry import capture_process_birth_token
    from agent_py_agent.agent.tooling.pty_sessions import PtyHostPolicy, PtySessionRegistry
    from agent_py_agent.agent.tooling.shell import ShellTool, ShellToolOptions

    ready = NetnsEgressReadiness(True, "NETNS_READY", "ok", ip_path="/sbin/ip", nft_path="/sbin/nft")
    monkeypatch.setattr(linux_sandbox, "_proc_mount_args", lambda: ["--dir", "/proc"])
    monkeypatch.setattr(netns_egress, "probe_netns_egress_readiness", lambda **_kw: ready)
    monkeypatch.setattr(egress_broker.platform, "system", lambda: "Linux")
    monkeypatch.setenv("MY_AGENT_EGRESS_LAYER", "netns")
    monkeypatch.setenv("MY_AGENT_NETNS_LEASE_DIR", str(tmp_path / "leases"))

    seen_ops: list[str] = []

    def fake_runner(argv: list[str], *, input_text: str | None = None, timeout: float = 5.0):
        seen_ops.append(" ".join(argv))
        return subprocess.CompletedProcess(argv, 0, "", "")

    mgr = NetnsEgressManager(
        config=NetnsEgressConfig(lease_dir=str(tmp_path / "leases")),
        runner=fake_runner,
        readiness_probe=lambda: ready,
        host_addrs_probe=lambda: "",
    )
    monkeypatch.setattr(netns_egress, "default_netns_manager", lambda: mgr)

    # 1) plugin_egress_plan / plugin_egress_spec 传播与禁网清空
    base_spec = AttemptSandboxSpec(
        attempt_view=tmp_path,
        staging_root=tmp_path,
        shared_workspace=tmp_path,
        owner_home=tmp_path,
        bwrap_path="/fake/bwrap",
    )
    planned_spec, p_plan = plugin_egress_plan(
        base_spec, {"mode": "allowlist", "allow": ["93.184.216.34:443"], "owner_id": "u-plugin"}
    )
    assert planned_spec.netns_egress_plan is not None and p_plan is not None
    p_plan.release()
    disabled_spec, disabled_plan = plugin_egress_plan(base_spec, {"mode": PLUGIN_OWNER_NETWORK_DISABLED_MODE})
    assert not disabled_spec.network_access and disabled_spec.netns_egress_plan is None and disabled_plan is None
    assert plugin_egress_spec(base_spec, {"mode": "allowlist", "allow": ["93.184.216.34:443"]}).netns_egress_plan is None

    # 2) ShellTool 前台执行与清理 + 启动失败时释放净零残留
    captured_specs: list[AttemptSandboxSpec] = []

    class _RecordingSandbox(AttemptExecutionSandbox):
        def require_ready(self):
            return linux_sandbox.SandboxReadiness(True, "SANDBOX_READY", "ok")

        def _linux_argv(self, command, **_kw):
            captured_specs.append(self.spec)
            return ["/bin/sh", "-c", "true"]

        def _macos_argv(self, command, **_kw):
            captured_specs.append(self.spec)
            return ["/bin/sh", "-c", "true"]

    class _FakeExecutor:
        def run(self, req):
            return subprocess.CompletedProcess(req.argv, 0, "fg-ok\n", "")

    tool = ShellTool(tmp_path, options=ShellToolOptions(default_timeout=10))
    tool.sandbox_factory = _RecordingSandbox
    tool.executor = _FakeExecutor()
    tool._sandbox_network_access = True
    tool._sandbox_network_egress = {"mode": "allowlist", "allow": ["93.184.216.34:443"], "owner_id": "u-fg"}

    out = shell._run_attempt_sandboxed_shell_command(tool, "echo fg", tmp_path, 10, None, None, None)
    assert out.stdout == "fg-ok\n"
    assert len(captured_specs) == 1 and captured_specs[0].netns_egress_plan is not None
    assert mgr.active_count() == 0

    def _fail_sandbox(_spec):
        raise shell.SandboxUnavailable("SANDBOX_UNAVAILABLE: SIMULATED")

    tool.sandbox_factory = _fail_sandbox
    with pytest.raises(shell.SandboxUnavailable):
        shell._run_attempt_sandboxed_shell_command(tool, "echo fail", tmp_path, 10, None, None, None)
    assert mgr.active_count() == 0

    # 3) ShellTool 后台启动失败立即释放 netns；成功启动则绑定到进程生命周期
    tool.sandbox_factory = _RecordingSandbox
    tool._background_launcher = None

    def refuse_before_spawn(_req, **_kwargs):
        raise BackgroundLaunchError(OSError("bg spawn fail"), {}, True)

    tool.launcher = refuse_before_spawn
    access_scope = SimpleNamespace(owner_home=str(tmp_path), conversation_id="conv-1")
    bg_fail = tool._start_background_command(
        "echo bg", tmp_path, (None, None, None), access_scope=access_scope
    )
    assert bg_fail.ok is False and mgr.active_count() == 0

    bg_proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
    try:
        birth = capture_process_birth_token(bg_proc.pid)
        assert birth
        tool.launcher = lambda req, **_kw: HostedBackgroundProcess(
            process=bg_proc,
            record={
                "session_id": "bg-1",
                "pid": bg_proc.pid,
                "pid_birth_token": birth,
                "child_pid": bg_proc.pid,
                "child_pid_birth_token": birth,
                "command": "echo bg",
                "started_at": time.time(),
                "cwd": str(tmp_path),
                "output_file": str(req.log_path),
                "status": "running",
                "access_scope": {"owner_home": str(tmp_path), "conversation_id": "conv-1"},
            },
            store_root=req.store_root,
        )
        monkeypatch.setattr(
            shell.process_registry,
            "attach",
            lambda rec, proc, root: SimpleNamespace(
                pid=bg_proc.pid,
                session_id="bg-1",
                child_pid=bg_proc.pid,
                output_file=tmp_path / "bg.log",
                access_scope=access_scope,
                store_root=root,
            ),
        )
        from agent_py_agent.agent.tooling import process_registry as pr_mod
        monkeypatch.setattr(shell.process_registry, "status", lambda *_a: {"status": "running"})
        monkeypatch.setattr(pr_mod, "completion_wake_facts", lambda _rec: {"yield_supported": False})
        bg_ok = tool._start_background_command("echo bg", tmp_path, (None, None, None), access_scope=access_scope)
        assert bg_ok.ok is True
        assert mgr.active_count() == 1
        active, = mgr._handles
        assert active.teardown().ok and mgr.active_count() == 0
    finally:
        bg_proc.terminate()
        bg_proc.wait(timeout=5)

    # 4) PtySessionRegistry: _spawn 失败释放 + 成功启动后 close() 确定性释放
    import pty as stdlib_pty

    pty_mgr = PtySessionRegistry()
    with monkeypatch.context() as mp:
        mp.setattr(pty_sessions, "_sandbox_exec", lambda *a, **kw: (["/bin/sh", "-c", "sleep 0.1"], False))
        mp.setattr(stdlib_pty, "openpty", lambda: (_ for _ in ()).throw(OSError("no pty")))
        with pytest.raises(OSError, match="no pty"):
            pty_mgr.start(
                "echo pty",
                tmp_path,
                host_policy=PtyHostPolicy(
                    egress_plan=plan_sandbox_egress({"mode": "public_only", "owner_id": "u-pty"}, network_access=True)
                ),
            )
    assert mgr.active_count() == 0

    pty_captured: list[AttemptSandboxSpec] = []

    def _fake_pty_sandbox_exec(*_args, host_policy=None, **_kwargs):
        pty_captured.append(host_policy)
        return ([sys.executable, "-c", "import time; time.sleep(10)"], False)

    monkeypatch.setattr(pty_sessions, "_sandbox_exec", _fake_pty_sandbox_exec)
    session = pty_mgr.start(
        "sleep 10",
        tmp_path,
        host_policy=PtyHostPolicy(
            egress_plan=plan_sandbox_egress({"mode": "public_only", "owner_id": "u-pty2"}, network_access=True)
        ),
    )
    assert len(pty_captured) == 1 and pty_captured[0].netns_egress_plan is not None
    assert mgr.active_count() == 1
    pty_mgr.close(session.session_id)
    assert mgr.active_count() == 0


def test_n2_partial_teardown_retains_handle_lease_and_retries_remaining_steps(tmp_path, monkeypatch):
    ready = NetnsEgressReadiness(True, "NETNS_READY", "ok", ip_path="/sbin/ip", nft_path="/sbin/nft")
    lease_dir = tmp_path / "leases"
    topo = allocate_netns_topology(slot_index=3, token="n2part03")
    plan = plan_netns_egress(
        NetworkEgressPolicy("allowlist", ("93.184.216.34:443",), (), (), "explicit"),
        topology=topo,
    )

    fail_veth = True
    cmds: list[list[str]] = []

    def flaky_runner(argv: list[str], *, input_text: str | None = None, timeout: float = 5.0):
        cmds.append(list(argv))
        if fail_veth and argv[:3] == ["/sbin/ip", "link", "del"]:
            return subprocess.CompletedProcess(argv, 1, "", "RTNETLINK answers: Device or resource busy")
        return subprocess.CompletedProcess(argv, 0, "", "")

    lease_cfg = NetnsEgressConfig(lease_dir=str(lease_dir))
    mgr = NetnsEgressManager(
        config=lease_cfg,
        runner=flaky_runner,
        readiness_probe=lambda: ready,
        host_addrs_probe=lambda: "",
    )
    handle = mgr.provision(plan)
    assert handle._subnet_lease is not None and not handle._subnet_lease.released
    assert mgr.active_count() == 1

    r1 = handle.teardown()
    assert r1.ok is False
    assert any("delete_veth_host" in err for err in r1.errors)
    assert "delete_host_nft" in r1.steps
    assert not handle.torn_down
    assert mgr.active_count() == 1
    assert not handle._subnet_lease.released

    # 第二次重试仅跑未完成的 host_veth_delete / netns_delete，不重复执行已清理的 host_nft_delete
    cmds.clear()
    fail_veth = False
    assert mgr._handles == {handle}
    report = handle.teardown()
    assert report.ok is True
    assert report.errors == ()
    assert handle.torn_down
    assert mgr.active_count() == 0
    assert handle._subnet_lease.released
    assert not any(c[:3] == ["/sbin/nft", "delete", "table"] for c in cmds)
    assert not any(c[:3] == ["/sbin/ip", "netns", "del"] for c in cmds)
    assert any(c[:3] == ["/sbin/ip", "link", "del"] for c in cmds)

    # ENOENT / Cannot find device / does not exist 视作已清理完成
    def already_absent_runner(argv: list[str], *, input_text: str | None = None, timeout: float = 5.0):
        if "delete" in argv or "del" in argv:
            return subprocess.CompletedProcess(argv, 1, "", "Error: Cannot find device or does not exist")
        return subprocess.CompletedProcess(argv, 0, "", "")

    mgr2 = NetnsEgressManager(
        config=NetnsEgressConfig(lease_dir=str(tmp_path / "leases2")),
        runner=already_absent_runner,
        readiness_probe=lambda: ready,
        host_addrs_probe=lambda: "",
    )
    h2 = mgr2.provision(plan)
    r2 = h2.teardown()
    assert r2.ok is True and r2.errors == ()
    assert mgr2.active_count() == 0

    # sandbox.py AttemptExecutionSandbox.run 检查 teardown().ok 并在失败时保留句柄与告警
    sb_mgr = NetnsEgressManager(
        config=NetnsEgressConfig(lease_dir=str(tmp_path / "leases-sb")),
        runner=lambda argv, **_kw: (
            subprocess.CompletedProcess(argv, 1, "", "busy")
            if argv[:3] == ["/sbin/ip", "link", "del"]
            else subprocess.CompletedProcess(argv, 0, "", "")
        ),
        readiness_probe=lambda: ready,
        host_addrs_probe=lambda: "",
    )
    monkeypatch.setattr(netns_egress, "default_netns_manager", lambda: sb_mgr)
    monkeypatch.setattr(netns_egress, "probe_netns_egress_readiness", lambda **_kw: ready)
    monkeypatch.setattr(linux_sandbox, "_proc_mount_args", lambda: ["--dir", "/proc"])
    sb_spec = AttemptSandboxSpec(
        attempt_view=tmp_path,
        staging_root=tmp_path,
        shared_workspace=tmp_path,
        owner_home=tmp_path,
        bwrap_path="/fake/bwrap",
        netns_egress_plan=plan,
    )
    sb = AttemptExecutionSandbox(sb_spec)
    sb._platform = "Linux"
    sb._ready = linux_sandbox.SandboxReadiness(True, "SANDBOX_READY", "ok")
    monkeypatch.setattr(sb, "_linux_argv", lambda cmd, **_kw: list(cmd))
    monkeypatch.setattr(subprocess, "run", lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "ran", ""))
    res = sb.run(["/bin/echo", "hi"])
    assert res.returncode == 0
    assert sb_mgr.active_count() == 1


def test_n3_netns_audit_counter_delta_flush_before_teardown_and_cap(tmp_path):
    paths = ensure_my_agent_home(tmp_path / "home")
    owner = ensure_owner_home(paths.root, OwnerIdentity.provider_user("feishu", "ou_n3_audit"))
    topo = allocate_netns_topology(slot_index=4, token="n3aud004")
    plan = plan_netns_egress(
        NetworkEgressPolicy("allowlist", ("198.51.100.10:443",), (), (), "explicit"),
        topology=topo,
        host_root=paths.root,
        owner_id=owner.owner_id,
        attempt_id="att-n3",
    )
    ready = NetnsEgressReadiness(True, "NETNS_READY", "ok", ip_path="/sbin/ip", nft_path="/sbin/nft")
    counts = {"meta": 5, "allow": 12}

    def counter_source(_handle):
        return {
            "nftables": [
                {
                    "rule": {
                        "table": topo.table_name,
                        "chain": "outbound",
                        "comment": "myagent:deny:EGRESS_METADATA_BLOCKED:169.254.0.0/16",
                        "expr": [{"counter": {"packets": counts["meta"], "bytes": 500}}],
                    }
                },
                {
                    "rule": {
                        "table": topo.table_name,
                        "chain": "outbound",
                        "comment": "myagent:allow:EGRESS_ALLOW_MATCH:198.51.100.10:443",
                        "expr": [{"counter": {"packets": counts["allow"], "bytes": 1200}}],
                    }
                },
            ]
        }

    op_order: list[str] = []

    def tracking_runner(argv: list[str], *, input_text: str | None = None, timeout: float = 5.0):
        op_order.append(" ".join(argv))
        return subprocess.CompletedProcess(argv, 0, "", "")

    mgr = NetnsEgressManager(
        config=NetnsEgressConfig(lease_dir=str(tmp_path / "leases")),
        runner=tracking_runner,
        readiness_probe=lambda: ready,
        host_addrs_probe=lambda: "",
        counter_source=counter_source,
    )
    handle = mgr.provision(plan)

    # 首次 flush 限制 max_events=1，另一条留待下拍，原计数来源仍在。
    s1 = handle.flush_netns_audit(max_events=1)
    assert s1 == {"emitted": 1, "dropped": 0, "errors": 0, "pending": 1}
    s2 = handle.flush_netns_audit()
    assert s2 == {"emitted": 1, "dropped": 0, "errors": 0, "pending": 0}
    # 计数未增长 -> 零新增
    assert handle.flush_netns_audit() == {"emitted": 0, "dropped": 0, "errors": 0, "pending": 0}

    # teardown 前先增量 flush +3 数据包，再执行 nft delete table
    counts["allow"] += 3
    op_order.clear()
    report = handle.teardown()
    assert report.ok
    assert any("nft delete table" in op for op in op_order)

    entries = EgressAuditStore(paths.root).page(owner_id=owner.owner_id)["entries"]
    netns_entries = [e for e in entries if e.get("protocol") == "netns"]
    assert len(netns_entries) == 3
    allow_packets = sum(e["packets"] for e in netns_entries if e["decision"] == "allow")
    deny_packets = sum(e["packets"] for e in netns_entries if e["decision"] == "deny")
    assert allow_packets == 15
    assert deny_packets == 5
    assert all(e["attempt_id"] == "att-n3" and e["policy_sha256"] == plan.policy_sha256 for e in netns_entries)
    assert all(e["direction"] == "outbound" for e in netns_entries)


def test_n4_loopback_rejection_mode_explicit():
    policy = NetworkEgressPolicy(
        "open",
        allow=("127.0.0.1:80", "localhost:80", "[::1]:80", "198.51.100.10:80"),
        source="explicit",
    )
    assert egress_decision("127.0.0.1", 80, policy, gateway_ports=()).allowed
    for lb in ("127.0.0.1", "127.255.0.1", "::1", "::ffff:127.0.0.1", "localhost", "api.localhost", "0.0.0.0", "::", "0x7f000001"):
        d = egress_decision(lb, 80, policy, gateway_ports=(), block_loopback=True)
        assert not d.allowed and d.code == "EGRESS_LOOPBACK_BLOCKED", lb


def test_n5_subnet_lease_flock_pruning_exhaustion_and_host_collision(tmp_path):
    # /28 共 16 个地址 -> 除去槽位 0 留作保留基段，实际提供 slot 1..3 共 3 个 /30 租约槽位
    cfg = NetnsEgressConfig(veth_ipv4_pool="10.220.0.0/28", ipv6_enabled=False, lease_dir=str(tmp_path / "l"))
    leases = [
        acquire_netns_subnet_lease(
            config=cfg,
            host_addrs_probe=lambda: "",
            pid_alive_probe=lambda _pid: True,
        )
        for _ in range(3)
    ]
    assert len({item.topology.host_ipv4 for item in leases}) == 3
    with pytest.raises(NetnsEgressError, match="NETNS_SUBNET_POOL_EXHAUSTED"):
        acquire_netns_subnet_lease(config=cfg, host_addrs_probe=lambda: "", pid_alive_probe=lambda _pid: True)

    # 释放 1 个后可立即复用空闲 /30 槽位
    assert leases[0].release() and leases[0].released
    reused = acquire_netns_subnet_lease(
        config=cfg,
        host_addrs_probe=lambda: "",
        pid_alive_probe=lambda _pid: True,
    )
    assert reused.slot_index == leases[0].slot_index
    leases[1].release()
    leases[2].release()
    reused.release()

    # 死 PID + 宿主接口不存在 -> 自动回收陈旧租约
    state_file = Path(cfg.lease_dir) / "leases.json"
    stale_topo = allocate_netns_topology(slot_index=1, token="stale01", config=cfg)
    state_file.write_text(
        json.dumps(
            {
                "1": {
                    "pid": 999999,
                    "netns_name": stale_topo.netns_name,
                    "veth_host": stale_topo.veth_host,
                    "veth_ns": stale_topo.veth_ns,
                    "host_ipv4": stale_topo.host_ipv4,
                    "ipv4_prefixlen": stale_topo.ipv4_prefixlen,
                    "host_ipv6": stale_topo.host_ipv6,
                }
            }
        ),
        encoding="utf-8",
    )
    reclaimed = acquire_netns_subnet_lease(
        config=cfg,
        host_addrs_probe=lambda: "",
        pid_alive_probe=lambda _pid: False,
    )
    assert reclaimed.slot_index == 1
    reclaimed.release()

    # 死 PID 但宿主 ip -o addr show 仍存在对应接口/网段 -> 绝不抢占，自动顺延到下一个槽位
    state_file.write_text(
        json.dumps(
            {
                "1": {
                    "pid": 999999,
                    "netns_name": stale_topo.netns_name,
                    "veth_host": stale_topo.veth_host,
                    "veth_ns": stale_topo.veth_ns,
                    "host_ipv4": stale_topo.host_ipv4,
                    "ipv4_prefixlen": stale_topo.ipv4_prefixlen,
                    "host_ipv6": stale_topo.host_ipv6,
                }
            }
        ),
        encoding="utf-8",
    )
    live_addr_line = f"12: {stale_topo.veth_host}    inet {stale_topo.host_ipv4}/30 scope global {stale_topo.veth_host}\n"
    skipped = acquire_netns_subnet_lease(
        config=cfg,
        host_addrs_probe=lambda: live_addr_line,
        pid_alive_probe=lambda _pid: False,
    )
    assert skipped.slot_index == 2
    skipped.release()


def test_n5_subnet_lease_multiprocess_concurrency(tmp_path):
    lease_dir = tmp_path / "mp-leases"
    ready_dir = tmp_path / "ready"
    ready_dir.mkdir()
    go_flag = tmp_path / "go.flag"
    repo_root = str(Path(__file__).resolve().parents[2])
    worker = (
        "import json,os,pathlib,sys,time\n"
        "from agent_py_agent.agent.attempt.netns_egress import NetnsEgressConfig, acquire_netns_subnet_lease\n"
        f"cfg = NetnsEgressConfig(veth_ipv4_pool='10.221.0.0/27', ipv6_enabled=False, lease_dir={str(lease_dir)!r})\n"
        f"(pathlib.Path({str(ready_dir)!r}) / f'{{os.getpid()}}.ready').write_text('1')\n"
        f"while not pathlib.Path({str(go_flag)!r}).exists(): time.sleep(0.005)\n"
        "lease = acquire_netns_subnet_lease(config=cfg, host_addrs_probe=lambda: '')\n"
        "print(json.dumps({'slot': lease.slot_index, 'cidr': lease.topology.host_ipv4}))\n"
        "sys.stdout.flush()\n"
        "time.sleep(0.25)\n"
        "lease.release()\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = repo_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", worker],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            cwd=repo_root,
        )
        for _ in range(4)
    ]
    deadline = time.monotonic() + 10.0
    while len(list(ready_dir.iterdir())) < 4 and time.monotonic() < deadline:
        time.sleep(0.01)
    go_flag.write_text("go")
    results = []
    for p in procs:
        out, err = p.communicate(timeout=15)
        assert p.returncode == 0, err
        results.append(json.loads(out.strip()))
    slots = [r["slot"] for r in results]
    assert len(set(slots)) == 4



# ----------------------------------------------------------------- 5. Round 3 (P1-4/P1-5/P1-6) 回归测试


def test_p1_4_nftables_grammar_comment_follows_verdict_all_modes():
    import re

    topo = allocate_netns_topology(slot_index=6, token="p14nft06")
    scenarios = [
        (
            NetworkEgressPolicy("open", allow=("198.51.100.10:443",), deny=("203.0.113.5:80",), denied_ports=(22, 25), source="explicit"),
            True,
            (8420, 9444),
            "strict",
            True,
        ),
        (
            NetworkEgressPolicy("public_only", deny=("203.0.113.9",), denied_ports=(25,), source="explicit"),
            True,
            (8420,),
            "local_only",
            False,
        ),
        (
            NetworkEgressPolicy("allowlist", allow=("198.51.100.10:443", "2001:db8::10:8443"), deny=("198.51.100.99",), denied_ports=(23,), source="explicit"),
            True,
            (8420,),
            "strict",
            True,
        ),
        (
            NetworkEgressPolicy("allowlist", source="explicit"),
            False,
            (8420,),
            "strict",
            True,
        ),
    ]
    for policy, enabled, gw_ports, drop_mode, bench_allowed in scenarios:
        cfg = NetnsEgressConfig(gateway_port_drop_mode=drop_mode, benchmark_resolution_allowed=bench_allowed)
        if enabled:
            plan = plan_netns_egress(policy, gateway_ports=gw_ports, config=cfg, topology=topo)
        else:
            plan = plan_netns_egress(None, network_enabled=False, gateway_ports=gw_ports, config=cfg, topology=topo)
        for text in (plan.netns_nftables_policy, plan.host_nftables_policy):
            assert re.search(r'comment\s+"[^"]*"\s+(drop|accept|return)\b', text) is None, text
            audited_lines = [line for line in text.splitlines() if '"myagent:' in line]
            assert audited_lines
            for line in audited_lines:
                assert re.search(r'\bcounter\s+(?:drop|accept)\s+comment\s+"myagent:', line), line


def test_p1_5_lease_release_oserror_retains_handle_and_retries_cleanly(tmp_path):
    ready = NetnsEgressReadiness(True, "NETNS_READY", "ok", ip_path="/sbin/ip", nft_path="/sbin/nft")
    lease_dir = tmp_path / "leases-p15"
    cfg = NetnsEgressConfig(lease_dir=str(lease_dir))
    plan = plan_netns_egress(
        NetworkEgressPolicy("allowlist", ("198.51.100.10:443",), (), (), "explicit"),
        config=cfg,
    )
    mgr = NetnsEgressManager(
        config=cfg,
        runner=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "", ""),
        readiness_probe=lambda: ready,
        host_addrs_probe=lambda: "",
    )
    handle = mgr.provision(plan)
    assert handle._subnet_lease is not None
    state_file = lease_dir / "leases.json"
    assert len(json.loads(state_file.read_text(encoding="utf-8"))) == 1

    orig_release = handle._subnet_lease.release
    should_fail = True

    def flaky_release() -> bool:
        if should_fail:
            raise OSError(errno.ENOSPC, "No space left on device")
        return orig_release()

    handle._subnet_lease.release = flaky_release  # type: ignore[method-assign]

    r1 = handle.teardown()
    assert r1.ok is False
    assert "release_subnet_lease" in r1.steps
    assert any("release_subnet_lease:OSError" in err for err in r1.errors)
    assert not handle.torn_down
    assert mgr.active_count() == 1
    assert len(json.loads(state_file.read_text(encoding="utf-8"))) == 1

    should_fail = False
    assert mgr._handles == {handle}
    report = handle.teardown()
    assert report.ok is True
    assert report.errors == ()
    assert handle.torn_down
    assert mgr.active_count() == 0
    assert len(json.loads(state_file.read_text(encoding="utf-8"))) == 0


def test_p1_6_audit_sqlite_lock_contention_freezes_batch_and_recovers_idempotently(tmp_path, monkeypatch):
    import sqlite3

    from agent_py_agent.agent.attempt import egress_audit as egress_audit_mod

    paths = ensure_my_agent_home(tmp_path / "home")
    owner = ensure_owner_home(paths.root, OwnerIdentity.provider_user("feishu", "ou_p16_lock"))
    store = EgressAuditStore(paths.root)
    # 预先通过一次普通写入初始化真实 events.sqlite3 与表结构，再在独立连接上持有 BEGIN IMMEDIATE 写锁
    store.append_broker_decision(
        owner_id=owner.owner_id,
        decision="allow",
        code="EGRESS_SEED",
        policy_mode="allowlist",
        protocol="netns",
        attempt_id="att-seed",
    )
    assert store.path.exists()

    ready = NetnsEgressReadiness(True, "NETNS_READY", "ok", ip_path="/sbin/ip", nft_path="/sbin/nft")
    lease_dir = tmp_path / "leases-p16"
    cfg = NetnsEgressConfig(lease_dir=str(lease_dir))

    def _provision_locked_and_teardown(attempt_id: str):
        plan = plan_netns_egress(
            NetworkEgressPolicy("allowlist", ("198.51.100.10:443",), (), (), "explicit"),
            config=cfg,
            host_root=paths.root,
            owner_id=owner.owner_id,
            attempt_id=attempt_id,
        )

        def counter_source(hdl):
            assert hdl.topology is not None
            return {
                "nftables": [
                    {
                        "rule": {
                            "table": hdl.topology.table_name,
                            "chain": "outbound",
                            "comment": "myagent:allow:EGRESS_ALLOWLISTED:198.51.100.10:443",
                            "expr": [{"counter": {"packets": 9, "bytes": 900}}],
                        }
                    }
                ]
            }

        mgr = NetnsEgressManager(
            config=cfg,
            runner=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "", ""),
            readiness_probe=lambda: ready,
            host_addrs_probe=lambda: "",
            counter_source=counter_source,
        )
        handle = mgr.provision(plan)
        locker = sqlite3.connect(str(store.path), isolation_level=None, timeout=5.0)
        locker.execute("BEGIN IMMEDIATE")
        try:
            with monkeypatch.context() as mp:
                mp.setattr(egress_audit_mod, "SQLITE_POOLED_CAPACITY_WAIT_SECONDS", 0.05)
                r1 = handle.teardown()
        finally:
            locker.execute("ROLLBACK")
            locker.close()

        assert r1.ok is False
        assert r1.audit_pending == 1
        assert r1.audit_errors >= 1
        assert any("flush_netns_audit:pending=1" in err for err in r1.errors)
        assert mgr.active_count() == 1
        assert not handle._kernel_cleaned_locked() and not handle._lease_released
        leases = json.loads((lease_dir / "leases.json").read_text(encoding="utf-8"))
        assert len(leases) == 1 and next(iter(leases.values()))["netns_name"] == handle.topology.netns_name
        assert handle._spool_path is not None and handle._spool_path.exists()
        return mgr, handle

    # 1) 经 handle.teardown() 恢复冻结审计并幂等验证
    mgr1, h1 = _provision_locked_and_teardown("att-p16-teardown")
    assert mgr1._handles == {h1}
    report = h1.teardown()
    assert report.ok is True
    assert report.audit_flushed == 1
    assert report.audit_pending == 0
    assert report.audit_errors == 0
    assert report.errors == ()
    assert h1.torn_down
    assert mgr1.active_count() == 0
    assert json.loads((lease_dir / "leases.json").read_text(encoding="utf-8")) == {}
    assert h1._spool_path is not None and not h1._spool_path.exists()

    # 重复 teardown & flush_netns_audit 均不得产生重复审计行
    assert h1.teardown().ok is True
    assert h1.flush_netns_audit() == {"emitted": 0, "dropped": 0, "errors": 0, "pending": 0}
    entries = [e for e in store.page(owner_id=owner.owner_id)["entries"] if e.get("attempt_id") == "att-p16-teardown"]
    assert len(entries) == 1 and entries[0]["packets"] == 9 and entries[0]["protocol"] == "netns"

    # 2) 经 handle.flush_netns_audit() 也可恢复冻结审计并完成注销
    mgr2, h2 = _provision_locked_and_teardown("att-p16-flush")
    flush_stats = h2.flush_netns_audit()
    assert flush_stats == {"emitted": 1, "dropped": 0, "errors": 0, "pending": 0}
    assert h2.torn_down
    assert mgr2.active_count() == 0
    assert json.loads((lease_dir / "leases.json").read_text(encoding="utf-8")) == {}
    assert h2._spool_path is not None and not h2._spool_path.exists()
    entries2 = [e for e in store.page(owner_id=owner.owner_id)["entries"] if e.get("attempt_id") == "att-p16-flush"]
    assert len(entries2) == 1 and entries2[0]["packets"] == 9
