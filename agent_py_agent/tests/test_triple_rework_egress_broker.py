"""三方审计返工 WS-B：出站代理路由租约与退役、发布事务、关闭竞态、请求成帧、Linux 转发器循环、bwrap allowlist 脚手架。

全部用真实 EgressBroker（注入解析器 / socket 目录）与本机回环源站，不连外网；bwrap 只构造 argv、不执行。
"""

from __future__ import annotations

import base64
import errno
import gc
import http.server
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.attempt import egress_broker, egress_forwarder
from agent_py_agent.agent.attempt.egress_broker import (
    EgressBroker,
    EgressUnavailable,
    plan_sandbox_egress,
)
from agent_py_agent.agent.contracts.gates.network_safety import NetworkEgressPolicy
from agent_py_agent.agent.tooling import sandbox as bwrap_sandbox

# 等待异步结果（隧道线程结束、监听线程退役）的上限（秒）。
_WAIT_SECONDS = 10.0
_GET = b"GET /t HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n"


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
    root = Path(tempfile.mkdtemp(prefix="egress-wsb-", dir="/private/tmp" if sys.platform == "darwin" else None))
    yield root
    shutil.rmtree(root, ignore_errors=True)


def _broker(socket_root=None, **kwargs):
    kwargs.setdefault("resolver", lambda host: {"allowed.test": ("127.0.0.1",)}[host])
    kwargs.setdefault("gateway_endpoint", lambda: ((), "not_applicable"))
    kwargs.setdefault("local_address_probe", lambda _value: None)
    return EgressBroker(upstream=None, socket_root=socket_root, **kwargs)


def _allow(*entries, mode="allowlist"):
    return NetworkEgressPolicy(mode, tuple(entries), (), (), "explicit")


def _auth(route):
    return "Proxy-Authorization: Basic " + base64.b64encode(f"egress:{route.token}".encode()).decode() + "\r\n"


def _plan(broker, owner, *allow, mode="allowlist"):
    record = {"mode": mode, "owner_id": owner, **({"allow": list(allow)} if allow else {})}
    return plan_sandbox_egress(record, network_access=True, platform_name="Darwin", broker=broker)


def _exchange(address, payload, *, family=socket.AF_INET, follow=b""):
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.settimeout(_WAIT_SECONDS)
    sock.connect(address)
    sock.sendall(payload)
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


def _connect_payload(route, port):
    return f"CONNECT 127.0.0.1:{port} HTTP/1.1\r\n{_auth(route)}\r\n".encode()


def _assert_one_route_retired(broker):
    # 显式清退与监听线程会竞争同一条路由，两个入口只提交一次退役。
    assert broker.reap_idle_routes() in (0, 1)
    snapshot = broker.snapshot()
    assert snapshot["routes"] == snapshot["route_leases"] == snapshot["active_sockets"] == 0
    assert snapshot["routes_retired_total"] == 1


def _wait_until(predicate, timeout=_WAIT_SECONDS):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def _open_fd_count():
    return len(os.listdir("/dev/fd"))


def _ticks(count=3):
    # 跨过若干个监听线程空闲周期，证明周期检查不会退役仍被持有的路由。
    time.sleep(egress_broker._EGRESS_ACCEPT_POLL_SECONDS * count)


# ----------------------------------------------------------------- B1 租约与退役


def test_released_leases_retire_routes_so_distinct_keys_never_hit_route_cap(monkeypatch):
    monkeypatch.setattr(egress_broker, "_EGRESS_BROKER_MAX_ROUTES_COUNT", 4)
    broker = _broker()
    baseline_fds = _open_fd_count()
    threads = []
    try:
        for index in range(3 * 4 + 1):
            plan = _plan(broker, f"cap-{index}", mode="public_only")
            assert plan.network_access and plan.route is not None, plan.fact
            threads.append(plan.lease._record.listener.thread)
            if index % 2:
                plan.release()
                plan.release()  # 幂等
            del plan  # 偶数轮只靠丢弃引用（租约被回收）释放
        gc.collect()
        broker.reap_idle_routes()
        snapshot = broker.snapshot()
        assert (snapshot["routes"], snapshot["route_leases"], snapshot["active_sockets"]) == (0, 0, 0)
        for thread in threads:
            thread.join(_WAIT_SECONDS)
        assert not any(thread.is_alive() for thread in threads)
        assert _open_fd_count() <= baseline_fds
    finally:
        broker.close()


def test_held_lease_keeps_idle_route_which_still_proxies_then_tick_retires_it(origin):
    broker = _broker()
    try:
        plan = _plan(broker, "held", f"127.0.0.1:{origin}")
        port = plan.route.port
        assert broker.reap_idle_routes() == 0
        _ticks()
        assert broker.snapshot()["routes"] == 1
        reply = _exchange(("127.0.0.1", port), _connect_payload(plan.route, origin), follow=_GET)
        assert reply.startswith(b"HTTP/1.1 200 Connection Established") and reply.endswith(b"hello /t")
        plan.release()
        # 不调 reap：监听线程自己的空闲周期在约一个轮询间隔内退役。
        assert _wait_until(lambda: broker.snapshot()["routes"] == 0)
        assert broker.snapshot()["routes_retired_total"] == 1
        with pytest.raises(OSError):
            socket.create_connection(("127.0.0.1", port), timeout=2).close()
    finally:
        broker.close()


def test_bind_process_keeps_route_until_real_process_exits():
    broker = _broker()
    try:
        plan = _plan(broker, "proc", mode="public_only")
        process = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
        plan.bind_process(process)
        assert process._my_agent_egress_lease is plan.lease
        del plan
        gc.collect()
        assert broker.reap_idle_routes() == 0 and broker.snapshot()["route_leases"] == 1  # 规划已丢弃，进程仍持有
        process.communicate(b"", timeout=30)
        assert process.returncode == 0
        _assert_one_route_retired(broker)
    finally:
        broker.close()


def test_bound_handle_garbage_collection_releases_lease():
    class _Handle:
        returncode = None

    broker = _broker()
    try:
        handle = _Handle()
        _plan(broker, "gc-handle", mode="public_only").bind_process(handle)
        assert broker.reap_idle_routes() == 0
        del handle
        gc.collect()
        _assert_one_route_retired(broker)
    finally:
        broker.close()


def test_released_lease_with_inflight_tunnel_retires_only_after_tunnel_ends(origin):
    broker = _broker()
    client = None
    try:
        plan = _plan(broker, "inflight", f"127.0.0.1:{origin}")
        client = socket.create_connection(("127.0.0.1", plan.route.port), timeout=_WAIT_SECONDS)
        client.sendall(_connect_payload(plan.route, origin))
        assert client.recv(4096).startswith(b"HTTP/1.1 200 Connection Established")
        plan.release()
        del plan
        assert broker.reap_idle_routes() == 0
        _ticks()
        snapshot = broker.snapshot()
        assert (snapshot["routes"], snapshot["route_leases"], snapshot["active_sockets"]) == (1, 0, 2)
        client.sendall(_GET)  # 租约已释放，在途隧道仍完整可用
        data = b""
        while not data.endswith(b"hello /t"):
            chunk = client.recv(65536)
            if not chunk:
                break
            data += chunk
        assert data.endswith(b"hello /t")
        client.close()
        assert _wait_until(lambda: broker.snapshot()["routes"] == 0)
    finally:
        if client is not None:
            client.close()
        broker.close()


def test_pinned_route_for_routes_are_never_retired(origin):
    broker = _broker()
    try:
        policy = _allow(f"127.0.0.1:{origin}")
        route = broker.route_for(policy, owner_id="pin", kind="tcp")
        lease = broker.acquire_route(policy, owner_id="pin", kind="tcp")
        assert lease.route == route
        lease.release()
        assert broker.reap_idle_routes() == 0
        _ticks()
        assert broker.snapshot()["routes"] == 1
        assert _exchange(("127.0.0.1", route.port), _connect_payload(route, origin), follow=_GET).endswith(b"hello /t")
    finally:
        broker.close()


# ----------------------------------------------------------------- B2 发布事务、关闭竞态、监听 FD


def _failing_accept_thread_namespace(failed):
    class _Thread(threading.Thread):
        def start(self):
            if not failed and self.name.startswith("egress-accept-"):
                failed.append(self._args[0])
                raise RuntimeError("can't start new thread")
            super().start()

    return SimpleNamespace(Thread=_Thread, Lock=threading.Lock, BoundedSemaphore=threading.BoundedSemaphore)


def test_accept_thread_start_failure_publishes_nothing_and_next_acquisition_serves(origin, monkeypatch):
    failed = []
    monkeypatch.setattr(egress_broker, "threading", _failing_accept_thread_namespace(failed))
    broker = _broker()
    try:
        plan = _plan(broker, "thread", f"127.0.0.1:{origin}")
        assert (plan.network_access, plan.route, plan.fact) == (False, None, "unavailable:EGRESS_BROKER_THREAD_UNAVAILABLE")
        assert egress_broker.egress_status()["last_unavailable"] == "unavailable:EGRESS_BROKER_THREAD_UNAVAILABLE"
        assert broker.snapshot()["routes"] == 0 and failed[0].sock.fileno() == -1
        retry = _plan(broker, "thread", f"127.0.0.1:{origin}")
        assert retry.network_access and retry.route.port != failed[0].route.port
        reply = _exchange(("127.0.0.1", retry.route.port), _connect_payload(retry.route, origin), follow=_GET)
        assert reply.endswith(b"hello /t")
    finally:
        broker.close()


def test_uds_thread_start_failure_removes_route_directory(origin, socket_root, monkeypatch):
    failed = []
    monkeypatch.setattr(egress_broker, "threading", _failing_accept_thread_namespace(failed))
    broker = _broker(socket_root)
    try:
        policy = _allow(f"127.0.0.1:{origin}")
        with pytest.raises(EgressUnavailable) as caught:
            broker.route_for(policy, owner_id="uds-thread", kind="uds")
        assert caught.value.reason == "EGRESS_BROKER_THREAD_UNAVAILABLE"
        assert failed[0].sock.fileno() == -1 and not any(socket_root.iterdir())
        route = broker.route_for(policy, owner_id="uds-thread", kind="uds")
        reply = _exchange(route.socket_path, f"CONNECT 127.0.0.1:{origin} HTTP/1.1\r\n\r\n".encode(),
                          family=socket.AF_UNIX, follow=_GET)
        assert reply.endswith(b"hello /t")
    finally:
        broker.close()


def test_tunnel_dispatched_after_close_registers_nothing_and_is_closed(origin):
    broker = _broker()
    route = broker.route_for(_allow(f"127.0.0.1:{origin}"), owner_id="late", kind="tcp")
    listener = broker._routes[route.key]
    broker.close()
    near, far = socket.socketpair()
    try:
        far.sendall(_connect_payload(route, origin))
        broker._dispatch(listener, near)
        assert _wait_until(lambda: near.fileno() == -1 and listener.tunnels == 0)
        far.settimeout(_WAIT_SECONDS)
        # 关闭时请求仍未读取，对端可能收到 EOF 或连接重置。
        try:
            assert far.recv(4096) == b""
        except ConnectionResetError as exc:
            assert exc.errno == errno.ECONNRESET
        snapshot = broker.snapshot()
        assert (snapshot["state"], snapshot["active_sockets"], snapshot["allowed_total"]) == ("closed", 0, 0)
    finally:
        near.close()
        far.close()


def test_close_while_connect_in_flight_leaves_no_active_sockets(origin):
    broker = _broker()
    entered, proceed = threading.Event(), threading.Event()
    pairs = []

    def blocked_connect(_decision):
        entered.set()
        proceed.wait(_WAIT_SECONDS)
        upstream, peer = socket.socketpair()
        pairs.append((upstream, peer))
        return upstream

    broker._connect = blocked_connect
    route = broker.route_for(_allow(f"127.0.0.1:{origin}"), owner_id="race", kind="tcp")
    client = socket.create_connection(("127.0.0.1", route.port), timeout=_WAIT_SECONDS)
    try:
        client.sendall(_connect_payload(route, origin))
        assert entered.wait(_WAIT_SECONDS)
        broker.close()
        proceed.set()
        assert _wait_until(lambda: bool(pairs) and pairs[0][0].fileno() == -1)
        pairs[0][1].settimeout(_WAIT_SECONDS)
        assert pairs[0][1].recv(4096) == b""
        snapshot = broker.snapshot()
        assert (snapshot["state"], snapshot["active_sockets"], snapshot["allowed_total"]) == ("closed", 0, 0)
    finally:
        proceed.set()
        client.close()
        for upstream, peer in pairs:
            upstream.close()
            peer.close()


def test_listener_bind_failure_closes_socket_and_route_directory(socket_root):
    deep = socket_root / ("d" * 90)  # 路由 socket 路径超过 AF_UNIX 上限，bind 必然失败
    deep.mkdir()
    broker = _broker(deep)
    try:
        with pytest.raises(EgressUnavailable) as caught:
            broker.route_for(_allow(mode="public_only"), owner_id="bind", kind="uds")
        assert caught.value.reason == "EGRESS_BROKER_LISTEN_FAILED"
        tb, frames = caught.value.__traceback__, []
        while tb is not None:
            frames.append(tb.tb_frame)
            tb = tb.tb_next
        sock = next(frame.f_locals["sock"] for frame in frames if frame.f_code.co_name == "_open_listener")
        assert sock.fileno() == -1
        assert not any(deep.iterdir()) and broker.snapshot()["routes"] == 0
    finally:
        broker.close()


# ----------------------------------------------------------------- B3 请求成帧


def _parse(raw: bytes):
    near, far = socket.socketpair()
    try:
        far.sendall(raw)
        near.settimeout(_WAIT_SECONDS)
        return egress_broker._read_request(near)
    finally:
        near.close()
        far.close()


@pytest.mark.parametrize("raw", [
    b"GET http://allowed.test/ HTTP/1.1\r\nX-A: one\nInjected: two\r\n\r\n",
    b"GET http://allowed.test/ HTTP/1.1\r\nX-A: one\rInjected: two\r\n\r\n",
    b"GET http://allowed.test/ HTTP/1.1\r\nX\nB: v\r\n\r\n",
    b"GET http://allowed.test/ HTTP/1.1\r\nX\rB: v\r\n\r\n",
    b"GET http://allowed.test/ HTTP/1.1\nX-A: v\r\n\r\n",
    b"GET http://allowed.test/\r HTTP/1.1\r\n\r\n",
    b"GET http://allowed\t.test/ HTTP/1.1\r\n\r\n",
    b"GET http://allowed.test/ HTTP/1.1\r\nX-A: a\x00b\r\n\r\n",
    b"GET http://allowed.test/ HTTP/1.1\r\nX-A: a\x7fb\r\n\r\n",
    b"GET http://allowed.test/ HTTP/1.1\r\nBad Name: v\r\n\r\n",
    b"GET http://allowed.test/ HTTP/1.1\r\nBad(Name): v\r\n\r\n",
    b"GET http://allowed.test/ HTTP/1.1\r\nX-\xe9: v\r\n\r\n",
    b"CONNECT allowed.test:443?q HTTP/1.1\r\n\r\n",
    b"CONNECT allowed.test:443#f HTTP/1.1\r\n\r\n",
])
def test_malformed_request_framing_is_rejected_with_400(raw):
    with pytest.raises(egress_broker._ProxyError) as caught:
        _parse(raw)
    assert (caught.value.status, caught.value.code) == (400, "EGRESS_REQUEST_INVALID")


def test_header_value_tab_and_plain_connect_still_parse():
    request = _parse(b"GET http://allowed.test/ HTTP/1.1\r\nX-A: a\tb\r\n\r\n")
    assert request.header("X-A") == "a\tb"
    assert (_parse(b"CONNECT allowed.test:443 HTTP/1.1\r\n\r\n").host, 443) == ("allowed.test", 443)


@pytest.mark.parametrize(("target", "host_line"), [
    ("http://allowed.test:8080/p?q=1", "Host: allowed.test:8080"),
    ("http://allowed.test/p?q=1", "Host: allowed.test"),
    ("http://[::1]:8080/p?q=1", "Host: [::1]:8080"),
])
def test_absolute_form_host_is_replaced_by_target_authority(target, host_line):
    request = _parse(f"GET {target} HTTP/1.1\r\nHost: evil.example\r\nhost: second.example\r\nX-Keep: 1\r\n"
                     "Proxy-Authorization: Basic eDp5\r\nConnection: keep-alive\r\n\r\n".encode())
    lines = egress_broker._origin_form_head(request).decode("latin-1").split("\r\n")
    assert lines[0] == "GET /p?q=1 HTTP/1.1"
    assert [line for line in lines if line.lower().startswith("host:")] == [host_line]
    assert "X-Keep: 1" in lines and not any(line.lower().startswith(("proxy-authorization", "connection: k"))
                                            for line in lines)
    assert lines[-3:] == ["Connection: close", "", ""]


@pytest.fixture
def recording_origin():
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(8)
    server.settimeout(0.1)
    heads, stop = [], threading.Event()

    def serve():
        while not stop.is_set():
            try:
                conn, _address = server.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            with conn:
                conn.settimeout(_WAIT_SECONDS)
                data = b""
                while b"\r\n\r\n" not in data:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                heads.append(data.split(b"\r\n\r\n", 1)[0].decode("latin-1"))
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    yield server.getsockname()[1], heads
    stop.set()
    thread.join(_WAIT_SECONDS)
    server.close()


@pytest.mark.parametrize("client_hosts", [("evil.example",), ("evil.example", "second.example")])
def test_origin_receives_exactly_one_host_equal_to_target_authority(recording_origin, client_hosts):
    port, heads = recording_origin
    broker = _broker()
    try:
        plan = _plan(broker, "host-rewrite", f"127.0.0.1:{port}")
        host_headers = "".join(f"Host: {value}\r\n" for value in client_hosts)
        reply = _exchange(("127.0.0.1", plan.route.port),
                          f"GET http://127.0.0.1:{port}/x HTTP/1.1\r\n{host_headers}{_auth(plan.route)}\r\n".encode())
        assert reply.startswith(b"HTTP/1.1 200 OK") and reply.endswith(b"ok")
        received = heads[-1].split("\r\n")
        assert [line for line in received if line.lower().startswith("host:")] == [f"Host: 127.0.0.1:{port}"]
    finally:
        broker.close()


# ----------------------------------------------------------------- B4 Linux 转发器循环


def test_forwarder_loop_survives_thread_start_and_accept_failures(socket_root, monkeypatch):
    upstream_path = str(socket_root / "u.sock")
    upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    upstream.bind(upstream_path)
    upstream.listen(8)
    upstream.settimeout(0.1)
    stop = threading.Event()

    def echo():  # 代替宿主出站代理：回显收到的字节
        while not stop.is_set():
            try:
                conn, _address = upstream.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            with conn:
                conn.settimeout(_WAIT_SECONDS)
                conn.sendall(b"echo:" + conn.recv(4096))

    class _OnceFailingThread(threading.Thread):
        failures = [1]

        def start(self):
            if self.failures[0]:
                self.failures[0] -= 1
                raise RuntimeError("can't start new thread")
            super().start()

    class _FlakyListener:
        def __init__(self, sock):
            self.sock, self.errors = sock, [OSError(errno.EMFILE, "Too many open files")]

        def accept(self):
            if self.errors:
                raise self.errors.pop()
            return self.sock.accept()

        def settimeout(self, value):
            self.sock.settimeout(value)

        def fileno(self):
            return self.sock.fileno()

    monkeypatch.setattr(egress_forwarder, "threading", SimpleNamespace(Thread=_OnceFailingThread))
    monkeypatch.setattr(egress_forwarder, "_FORWARDER_PARENT_POLL_SECONDS", 0.05)
    echo_thread = threading.Thread(target=echo, daemon=True)
    echo_thread.start()
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)
    port = listener.getsockname()[1]
    flaky = _FlakyListener(listener)
    loop = threading.Thread(target=egress_forwarder._accept_loop, args=(flaky, upstream_path, os.getppid()),
                            daemon=True)
    loop.start()
    try:
        assert _wait_until(lambda: not flaky.errors)  # 首次 accept 的 EMFILE 已发生，循环未退出
        first = socket.create_connection(("127.0.0.1", port), timeout=_WAIT_SECONDS)
        assert first.recv(16) == b""  # 转发线程起不来：只关闭这个客户端
        first.close()
        second = socket.create_connection(("127.0.0.1", port), timeout=_WAIT_SECONDS)
        second.sendall(b"ping")
        data = b""
        while len(data) < len(b"echo:ping"):
            chunk = second.recv(64)
            if not chunk:
                break
            data += chunk
        second.close()
        assert data == b"echo:ping" and loop.is_alive()
    finally:
        listener.close()
        loop.join(_WAIT_SECONDS)
        stop.set()
        echo_thread.join(_WAIT_SECONDS)
        upstream.close()
    assert not loop.is_alive()  # 只有监听真正关闭才结束


# ----------------------------------------------------------------- B5 bwrap allowlist 脚手架


def test_allowlist_scaffold_creates_egress_mount_point_before_root_remount(tmp_path, monkeypatch):
    monkeypatch.setattr(bwrap_sandbox, "_proc_mount_args", lambda: ["--dir", "/proc"])
    home, system = tmp_path / "home", tmp_path / "system"
    home.mkdir()
    system.mkdir()
    egress_dir = tmp_path / "run" / "my-agent-egress-x" / "0123456789abcdef0123"
    egress_dir.mkdir(parents=True)
    spec = bwrap_sandbox.SandboxSpec(owner_home=home, workspace=home, write_roots=(home,), bwrap_path="/fake/bwrap",
                                     read_only_root=True, read_mode="allowlist", system_read_roots=(system,))
    plain = bwrap_sandbox.build_bwrap_argv(spec)
    routed = bwrap_sandbox.build_bwrap_argv(replace(spec, egress_socket_dir=egress_dir))
    remount = next(index for index in range(len(routed) - 1) if routed[index:index + 2] == ["--remount-ro", "/"])
    scaffold = {routed[index + 1] for index in range(remount) if routed[index] == "--dir"}
    expected = {str(egress_dir), *(str(parent) for parent in egress_dir.parents if parent != Path("/"))}
    assert expected <= scaffold
    bind = next(index for index in range(remount, len(routed) - 2)
                if routed[index:index + 3] == ["--ro-bind", str(egress_dir), str(egress_dir)])
    assert bind > remount
    # 无出站目录时 argv 不受影响：去掉新增脚手架与末尾出站挂载后，与无出站 argv 逐项相同。
    plain_dirs = {plain[index + 1] for index in range(len(plain) - 1) if plain[index] == "--dir"}
    added = expected - plain_dirs
    stripped, index = [], 0
    while index < len(routed):
        if routed[index] == "--dir" and routed[index + 1] in added:
            index += 2
        elif index == bind:
            index += 3
        else:
            stripped.append(routed[index])
            index += 1
    assert stripped == plain and not any(str(egress_dir) in item for item in plain)


# ----------------------------------------------------------------- B1 消费方锚定（PTY / 后台 run_command）


def test_pty_session_process_keeps_egress_route_after_plan_is_dropped(tmp_path, monkeypatch):
    from agent_py_agent.agent.tooling import pty_sessions as pty

    # 本环境不能嵌套 Seatbelt：与 test_pty_sessions 相同，把 _sandbox_exec 换成直跑命令，只测租约锚定。
    monkeypatch.setattr(pty, "_sandbox_exec", lambda command, target, owner_home=None, protected_persona_root=None,
                        **_kw: (command, True))
    broker = _broker()
    session = None
    try:
        plan = _plan(broker, "pty", mode="public_only")
        lease = plan.lease
        command = f"{sys.executable} -c 'import sys; sys.stdin.read()'"
        session = pty.pty_session_registry.start(command, tmp_path,
                                                 host_policy=pty.PtyHostPolicy((), True, egress_plan=plan))
        raw = session.process.raw
        assert raw._my_agent_egress_lease is lease
        del plan, lease
        gc.collect()
        assert broker.reap_idle_routes() == 0 and broker.snapshot()["route_leases"] == 1
        pty.pty_session_registry.close(session.session_id)
        assert _wait_until(lambda: raw.poll() is not None)  # 会话已清退，测试侧可回收
        _assert_one_route_retired(broker)
    finally:
        if session is not None and not session.closed:
            pty.pty_session_registry.close(session.session_id)
        broker.close()


@pytest.mark.parametrize("launch_fails", [False, True])
def test_background_run_command_binds_egress_lease_to_hosted_process(tmp_path, monkeypatch, launch_fails):
    from agent_py_agent.agent.tooling import shell
    from agent_py_agent.agent.tooling.background_process_launch import HostedBackgroundProcess
    from agent_py_agent.agent.tooling.process_registry import ProcessRegistry
    from agent_py_agent.agent.tooling.process_scope import ProcessAccessScope

    broker = _broker()
    process = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
    try:
        monkeypatch.setattr(shell, "_sandbox_network_plan", lambda _tool: _plan(broker, "bg", mode="public_only"))
        monkeypatch.setattr(shell, "_background_command_argv", lambda *_args, **_kwargs: ["true"])

        def launch(request, **_kwargs):
            if launch_fails:
                raise OSError("launch failed")
            return HostedBackgroundProcess(process, {"session_id": "bg-session"}, request.store_root)

        def attach(*_args):
            raise RuntimeError("attach unconfirmed")  # 交接确认失败：结果未知，进程仍归后台

        monkeypatch.setattr(shell, "start_background_process", launch)
        registry = ProcessRegistry()
        monkeypatch.setattr(registry, "attach", attach)
        monkeypatch.setattr(shell, "process_registry", registry)
        owner_home = str((tmp_path / "owner").resolve())
        outcome = shell.ShellTool(tmp_path)._start_background_command(
            "true", tmp_path, (None, None, None), ProcessAccessScope("owner-bg", "thread-bg", owner_home))
        gc.collect()
        if launch_fails:
            assert outcome.effect_outcome == "not_started"
            assert not hasattr(process, "_my_agent_egress_lease")
            _assert_one_route_retired(broker)
            return
        assert outcome.effect_outcome == "unknown"
        assert outcome.reported_error_code == "BACKGROUND_SESSION_ATTACH_UNCONFIRMED"
        assert isinstance(process._my_agent_egress_lease, egress_broker.RouteLease)
        assert broker.reap_idle_routes() == 0  # 规划已丢弃，后台宿主进程仍持有路由
        process.communicate(b"", timeout=30)
        _assert_one_route_retired(broker)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=30)
        broker.close()
