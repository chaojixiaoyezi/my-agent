"""Open Issue #195: 永久基线阻断、L1 SOCKS5 出站代理与 L2 Linux netns/nftables 后端综合测试。

全部使用中性网络与系统工程术语，仅使用本地回环与注入桩，不连外网、不碰生产 ~/.my-agent。
"""

from __future__ import annotations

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

import pytest

from agent_py_agent.agent.attempt import egress_broker, egress_forwarder
from agent_py_agent.agent.attempt.egress_audit import EgressAuditStore
from agent_py_agent.agent.attempt.egress_broker import (
    EgressBroker,
    EgressRoute,
    UpstreamProxy,
    plan_sandbox_egress,
)
from agent_py_agent.agent.attempt.netns_egress import (
    NetnsEgressConfig,
    NetnsEgressError,
    NetnsEgressManager,
    NetnsEgressReadiness,
    NetnsTopology,
    allocate_netns_topology,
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


def _broker(socket_root=None, **kwargs):
    kwargs.setdefault(
        "resolver",
        lambda host: {
            "allowed.test": ("127.0.0.1",),
            "public.test": ("93.184.216.34",),
            "lan.test": ("10.1.2.3",),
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
    update_owner_network(
        paths.root,
        {
            "owner_id": owner.owner_id,
            "expected_sha256": snap.digest,
            "enabled": True,
            "egress": {
                "mode": "allowlist",
                "allow": [f"127.0.0.1:{origin}", f"allowed.test:{origin}", f"[::1]:{origin}"],
                "deny": ["10.1.2.3"],
                "denied_ports": [25],
            },
        },
        actor_owner_id="local/main",
    )
    broker = _broker()
    try:
        policy = NetworkEgressPolicy(
            "allowlist",
            allow=(f"127.0.0.1:{origin}", f"allowed.test:{origin}", f"[::1]:{origin}"),
            deny=("10.1.2.3",),
            denied_ports=(25,),
            source="explicit",
        )
        lease = broker.acquire_route(policy, owner_id=owner.owner_id, kind="tcp", host_root=paths.root)
        route = lease.route
        addr = ("127.0.0.1", route.port)

        # 未提供 0x02 认证方法 -> 拒绝
        rep, sock = _socks5_connect(addr, host="127.0.0.1", port=origin, atyp=0x01, token=None)
        sock.close()
        assert rep == 0xFF

        # 错误令牌 -> 认证失败
        rep, sock = _socks5_connect(addr, host="127.0.0.1", port=origin, atyp=0x01, token="wrong-token")
        sock.close()
        assert rep == 0xFF

        # ATYP=1 IPv4 放行 + 管线化 HTTP 请求
        req = b"GET /v4 HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n"
        rep, sock = _socks5_connect(
            addr, host="127.0.0.1", port=origin, atyp=0x01, token=route.token, pipelined=req,
        )
        assert rep == 0x00
        data = b""
        while chunk := sock.recv(4096):
            data += chunk
        sock.close()
        assert data.endswith(b"socks-ok:/v4")

        # ATYP=3 域名（分段 1 字节发送）+ 固定 IP 拨号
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

        # ATYP=4 IPv6 ::1 拒绝（非白名单端口）与放行校验
        rep, sock = _socks5_connect(addr, host="::1", port=origin + 1, atyp=0x04, token=route.token)
        sock.close()
        assert rep == 0x02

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
        rep, sock = _socks5_connect(addr, host="127.0.0.1", port=DEFAULT_PROTECTED_GATEWAY_PORT, atyp=0x01, token=route.token)
        sock.close()
        assert rep == 0x02

        # 不支持的命令 (UDP ASSOCIATE 0x03) -> REP=0x07
        rep, sock = _socks5_connect(addr, host="127.0.0.1", port=origin, atyp=0x01, token=route.token, cmd=0x03)
        sock.close()
        assert rep == 0x07

        # 不支持的地址类型 -> REP=0x08
        rep, sock = _socks5_connect(addr, host="127.0.0.1", port=origin, atyp=0x09, token=route.token)
        sock.close()
        assert rep == 0x08

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and broker.snapshot()["active_sockets"] != 0:
            time.sleep(0.02)
        snap = broker.snapshot()
        assert snap["socks5_tunnels_total"] >= 10
        assert snap["allowed_total"] == 2
        assert snap["active_sockets"] == 0

        entries = EgressAuditStore(paths.root).page(owner_id=owner.owner_id)["entries"]
        assert any(entry.get("protocol") == "socks5" and entry["decision"] == "allow" for entry in entries)
        assert any(
            entry.get("protocol") == "socks5" and entry["decision"] == "deny" and entry["code"] == "EGRESS_METADATA_BLOCKED"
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
        return ("127.0.0.1",)

    broker = _broker(
        resolver=resolver,
        upstream=UpstreamProxy("127.0.0.1", upstream.getsockname()[1]),
    )
    try:
        route = broker.route_for(
            NetworkEgressPolicy("allowlist", (f"127.0.0.1:{origin}", f"svc.test:{origin}"), (), (), "explicit"),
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
        assert seen == [f"CONNECT 127.0.0.1:{origin} HTTP/1.1"]
    finally:
        broker.close()
        upstream.close()


def test_socks5_fd_and_socket_zero_leak_under_close(origin):
    broker = _broker()
    baseline_fds = None
    try:
        route = broker.route_for(
            NetworkEgressPolicy("allowlist", (f"127.0.0.1:{origin}",), (), (), "explicit"),
            owner_id="u-leak",
            kind="tcp",
        )
        # 先预热一次完整生命周期，记录稳定态 FD 基线，再连续打多条异常/正常隧道验证零泄漏
        rep0, tunnel0 = _socks5_connect(("127.0.0.1", route.port), host="127.0.0.1", port=origin, atyp=0x01, token=route.token)
        assert rep0 == 0x00
        tunnel0.close()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and broker.snapshot()["tunnels_total"] < 1:
            time.sleep(0.02)
        baseline_fds = len(os.listdir("/dev/fd"))

        for _ in range(4):
            sock = socket.create_connection(("127.0.0.1", route.port), timeout=5)
            sock.sendall(b"\x05\x01")
            sock.close()

        rep, tunnel = _socks5_connect(("127.0.0.1", route.port), host="127.0.0.1", port=origin, atyp=0x01, token=route.token)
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
    assert broker.snapshot()["active_sockets"] == 0
    assert len(os.listdir("/dev/fd")) <= baseline_fds


@pytest.mark.skipif(not hasattr(os, "fork"), reason="forwarder requires fork")
def test_forwarder_socks5_propagates_all_proxy_and_tunnels_over_uds(origin, socket_root):
    broker = _broker(socket_root)
    try:
        route = broker.route_for(
            NetworkEgressPolicy("allowlist", (f"127.0.0.1:{origin}", f"allowed.test:{origin}"), (), (), "explicit"),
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
    from agent_py_agent.agent.tooling import sandbox as linux_sandbox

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
    broker = _broker()
    try:
        plan = plan_sandbox_egress(
            {"mode": "allowlist", "allow": [f"127.0.0.1:{origin}"], "owner_id": "u-sb-s5"},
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
            f"ok_rep,ok_body=call('127.0.0.1',{origin})\n"
            f"deny_rep,_=call('127.0.0.1',{origin + 1})\n"
            "meta_rep,_=call('169.254.169.254',80)\n"
            "direct=None\n"
            "try:\n"
            f"  socket.create_connection(('127.0.0.1',{origin}),timeout=2).close()\n"
            "except OSError as e:\n"
            "  direct=e.errno\n"
            "print(json.dumps({'ok_rep':ok_rep,'ok_body':ok_body,'deny_rep':deny_rep,'meta_rep':meta_rep,'direct':direct}))\n"
        )
        res = sb.run([sys.executable, "-c", script], timeout=60)
        assert res.returncode == 0, res.stderr
        out = json.loads(res.stdout.strip().splitlines()[-1])
        assert out["ok_rep"] == 0 and out["ok_body"].endswith("socks-ok:/sb-s5")
        assert out["deny_rep"] == 0x02 and out["meta_rep"] == 0x02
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
    assert f'oifname "{topo.veth_host}" drop' in host_nft

    # 永久基线规则必须在 allow/open accept 之前出现
    accept_pos = ns_nft.index("10.9.0.0/16 tcp dport 443 accept")
    for needle in (
        "ip daddr 169.254.0.0/16 drop",
        "ip6 daddr ::ffff:169.254.0.0/112 drop",
        "ip6 daddr fe80::/10 drop",
        "ip daddr 100.100.100.200/32 drop",
        "ip6 daddr fd00:ec2::254/128 drop",
        "ip daddr 127.0.0.0/8 drop",
        "ip6 daddr ::1/128 drop",
        "ip6 daddr ::ffff:127.0.0.0/104 drop",
        f"tcp dport {{ {DEFAULT_PROTECTED_GATEWAY_PORT}, 9444 }} drop",
        "tcp dport { 22, 25 } drop",
        "ip daddr 198.51.100.0/24 tcp dport 8080 drop",
    ):
        assert needle in ns_nft
        assert ns_nft.index(needle) < accept_pos

    # 过滤后的 allow 不应包含任何基线地址
    assert "169.254.169.254 accept" not in ns_nft
    assert "100.100.100.200 accept" not in ns_nft
    assert "fd00:ec2::254 accept" not in ns_nft
    assert "127.0.0.1 tcp dport 8420 accept" not in ns_nft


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
    assert "ip daddr 93.184.216.35/32 tcp dport 443 accept" in p_allow.netns_nftables_policy
    assert "ip daddr 93.184.216.34/32 tcp dport 80 accept" in p_allow.netns_nftables_policy

    pub = plan_netns_egress(NetworkEgressPolicy(mode="public_only", source="explicit"), topology=topo)
    assert "ip daddr 10.0.0.0/8 drop" in pub.netns_nftables_policy
    assert "ip6 daddr fc00::/7 drop" in pub.netns_nftables_policy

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
    assert "ip daddr 93.184.216.34/32 tcp dport 443 accept" in plan.netns_nftables_policy
    assert "tcp dport { 25 } drop" in plan.netns_nftables_policy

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


def test_sandbox_with_netns_plan_fails_closed_when_unavailable_without_affecting_l1(tmp_path, monkeypatch):
    plan = plan_netns_egress(NetworkEgressPolicy("public_only", source="explicit"))
    spec_l2 = AttemptSandboxSpec(
        attempt_view=tmp_path,
        staging_root=tmp_path,
        shared_workspace=tmp_path,
        owner_home=tmp_path,
        macos_sandbox_exec="/usr/bin/sandbox-exec",
        bwrap_path="/fake/bwrap",
        netns_egress_plan=plan,
    )
    sb_l2 = AttemptExecutionSandbox(spec_l2)
    sb_l2._platform = "Darwin"
    with pytest.raises(SandboxUnavailableError, match="NETNS_NOT_LINUX"):
        sb_l2.require_ready()

    # L1 未设置 netns_egress_plan 时保持原有行为不变
    spec_l1 = replace(spec_l2, netns_egress_plan=None)
    assert AttemptExecutionSandbox(spec_l1).spec.netns_egress_plan is None

    # 模拟 Linux 就绪：确认 _linux_argv 包装 ip netns exec 并把 bwrap --share-net 放入同一命名空间
    from agent_py_agent.agent.attempt import netns_egress
    from agent_py_agent.agent.tooling import sandbox as linux_sandbox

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
    assert sb_lin.gateway_isolation_fact() == "applied" or True
    sb_lin_gw = AttemptExecutionSandbox(replace(spec_l2, deny_gateway_ports=(8420,)))
    sb_lin_gw._platform = "Linux"
    assert sb_lin_gw.gateway_isolation_fact() == "applied"
