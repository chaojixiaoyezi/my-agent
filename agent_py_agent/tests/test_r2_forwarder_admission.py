"""Linux 回环转发器的连接准入、FD 回收及私有命名空间回归。"""

import errno
import os
import selectors
import shutil
import socket
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.attempt import egress_broker, egress_forwarder, sandbox


class _ScriptedListener:
    def __init__(self, accept):
        self._accept = accept

    def settimeout(self, _timeout):
        pass

    def fileno(self):
        return 1

    def accept(self):
        return self._accept(), None


class _DeferredThread:
    def __init__(self, *, target, args, daemon):
        assert daemon
        self._target = target
        self._args = args

    def run(self):
        self._target(*self._args)


def _pairs(count, stack):
    pairs = []
    for _ in range(count):
        client, peer = socket.socketpair()
        pairs.append((stack.enter_context(client), stack.enter_context(peer)))
        peer.settimeout(2)
    return pairs


def _end_accept():
    raise OSError(errno.EBADF, "listener closed")


@pytest.mark.parametrize("failure", ["socket", "connect", "register", "complete"])
def test_deferred_worker_refuses_before_thread_or_upstream_and_returns_fds(monkeypatch, failure):
    """准入期间调度器不运行 worker，下一次连接必须在构造线程之前关闭。"""
    with ExitStack() as stack:
        pairs = _pairs(3, stack)
        threads = []
        upstreams = []
        real_selector = selectors.DefaultSelector
        opened_selectors = []

        class Upstream:
            def __enter__(self):
                self.sock, self.peer = socket.socketpair()
                self.peer.shutdown(socket.SHUT_WR)
                upstreams.append(self)
                return self

            def __exit__(self, *_exc):
                self.sock.close()
                self.peer.close()

            def fileno(self):
                return self.sock.fileno()

            def connect(self, _address):
                if failure == "connect":
                    raise OSError(errno.ENOENT, "test Unix endpoint missing")

            def __getattr__(self, name):
                return getattr(self.sock, name)

        class Selector:
            def __init__(self):
                self.raw = real_selector()
                self.closed = False
                opened_selectors.append(self)

            def register(self, *args):
                if failure == "register" and self.raw.get_map():
                    raise OSError(errno.EIO, "test selector registration failure")
                return self.raw.register(*args)

            def close(self):
                self.raw.close()
                self.closed = True

            def __getattr__(self, name):
                return getattr(self.raw, name)

        def create_socket(family, kind):
            assert (family, kind) == (socket.AF_UNIX, socket.SOCK_STREAM)
            if failure == "socket":
                raise OSError(errno.EMFILE, "test Unix socket creation failure")
            return Upstream()

        class DeferredThread(_DeferredThread):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                threads.append(self)

            def start(self):
                pass

        def arrivals():
            for client, peer in pairs[:2]:
                peer.shutdown(socket.SHUT_WR)
                yield client
            assert len(threads) == 1
            assert not upstreams
            assert pairs[1][1].recv(1) == b""
            threads[0].run()
            assert pairs[0][0].fileno() == -1
            assert all(upstream.fileno() == -1 and upstream.peer.fileno() == -1 for upstream in upstreams)
            assert all(selector.closed for selector in opened_selectors)
            pairs[2][1].shutdown(socket.SHUT_WR)
            yield pairs[2][0]
            assert len(threads) == 2
            threads[1].run()
            assert pairs[2][0].fileno() == -1
            assert all(upstream.fileno() == -1 and upstream.peer.fileno() == -1 for upstream in upstreams)
            assert all(selector.closed for selector in opened_selectors)
            _end_accept()

        requests = arrivals()
        with monkeypatch.context() as patch:
            patch.setattr(egress_forwarder, "threading", SimpleNamespace(Thread=DeferredThread))
            patch.setattr(egress_forwarder, "socket", SimpleNamespace(
                AF_UNIX=socket.AF_UNIX, SOCK_STREAM=socket.SOCK_STREAM, SHUT_WR=socket.SHUT_WR, socket=create_socket,
            ))
            patch.setattr(egress_forwarder, "selectors", SimpleNamespace(
                DefaultSelector=Selector, EVENT_READ=selectors.EVENT_READ,
            ))
            egress_forwarder._accept_loop(_ScriptedListener(lambda: next(requests)), "unused", os.getppid())


@pytest.mark.parametrize("failure", ["setup", "start"])
def test_setup_or_start_failure_returns_slot_and_keeps_listener(monkeypatch, failure):
    with ExitStack() as stack:
        ((first, first_peer), (second, _second_peer)) = _pairs(2, stack)
        threads = []

        class FailingSetup:
            def settimeout(self, _timeout):
                raise OSError(errno.EIO, "test client setup failure")

            def close(self):
                first.close()

        class Thread(_DeferredThread):
            def start(self):
                threads.append(self)
                if failure == "start" and len(threads) == 1:
                    raise RuntimeError("test worker start failure")

        def arrivals():
            yield FailingSetup() if failure == "setup" else first
            assert first_peer.recv(1) == b""
            yield second
            assert len(threads) == (2 if failure == "start" else 1)
            threads[-1].run()
            assert second.fileno() == -1
            _end_accept()

        requests = arrivals()
        monkeypatch.setattr(egress_forwarder, "threading", SimpleNamespace(Thread=Thread))
        egress_forwarder._accept_loop(_ScriptedListener(lambda: next(requests)), "", os.getppid(), max_tunnels=1)


@pytest.mark.parametrize("max_tunnels", [0, 3])
def test_launcher_transmits_effective_route_budget(max_tunnels):
    route = egress_broker.EgressRoute("uds", "test", "test", "public_only",
                                     socket_path="/test/route/egress.sock", max_tunnels=max_tunnels)
    spec = sandbox.SandboxSpec(owner_home=Path("/test"), workspace=Path("/test"))
    updated, argv = sandbox._linux_egress_spec(spec, route, ["/bin/true"])
    assert updated.egress_socket_dir == Path(route.socket_path).parent
    assert argv[1:4] == ["-I", "-S", "-B"]
    assert argv[5:] == [
        "--uds", route.socket_path, "--max-tunnels",
        str(max_tunnels or egress_broker._EGRESS_ROUTE_MAX_TUNNELS_COUNT), "--", "/bin/true",
    ]


def test_legacy_cli_keeps_command_arguments_and_omits_route_budget():
    assert egress_forwarder._parse(["--uds", "sock", "--", "cmd", "--max-tunnels"]) == (
        "sock", ["cmd", "--max-tunnels"], None,
    )


def test_native_namespace_admission_and_fd_return():
    bwrap = shutil.which("bwrap")
    if sys.platform != "linux" or not bwrap:
        pytest.skip("需 Linux 与 bubblewrap")

    bwrap_args = [bwrap, "--die-with-parent", "--unshare-net", "--ro-bind", "/", "/", "--dev", "/dev", "--"]
    preflight = subprocess.run([*bwrap_args, sys.executable, "-I", "-S", "-B", "-c", "pass"],
                               capture_output=True, timeout=8, check=False)
    if preflight.returncode:
        pytest.skip(f"无法启动测试所需的独立网络命名空间: {preflight.stderr.decode(errors='replace').strip()}")

    # 两端由测试独占，只有普通本地 HTTP 报文。stdin/Unix socket 同步由宿主编排。
    child = """
import os
from pathlib import Path
import re
import socket
import sys
import time
from urllib.parse import urlsplit

assert os.readlink('/proc/self/ns/net') != sys.argv[1]
pid = os.getpid()
forwarder, = Path(f'/proc/{pid}/task/{pid}/children').read_text().split()
proc = Path('/proc') / forwarder
def fds():
    return len(list((proc / 'fd').iterdir()))

def fd_targets():
    result = {}
    for entry in (proc / 'fd').iterdir():
        try:
            result[entry.name] = os.readlink(entry)
        except FileNotFoundError:
            result[entry.name] = 'closed during observation'
    return result

def libffi_fds(targets):
    return {fd: target for fd, target in targets.items()
            if target.startswith('/') and re.fullmatch(r'libffi[.]so(?:[.][0-9]+)*', Path(target).name)}

address = ('127.0.0.1', urlsplit(os.environ['HTTP_PROXY']).port)
request = b'GET / HTTP/1.1\\r\\nHost: local.test\\r\\nConnection: close\\r\\n\\r\\n'
response = b'HTTP/1.1 200 OK\\r\\nContent-Length: 2\\r\\nConnection: close\\r\\n\\r\\nok'
with socket.create_connection(address, timeout=5) as first:
    first.sendall(request)
    assert sys.stdin.readline().strip() == 'held'
    held_targets = fd_targets()
    # ctypes 初始化发生在 accept 前。启用静态跳板的 libffi 会保留一个库文件 FD。
    runtime_fds = libffi_fds(held_targets)
    assert len(runtime_fds) <= 1, held_targets
    baseline = 4 + len(runtime_fds)  # 标准流、监听器与进程级库文件。
    held = len(held_targets)
    assert held == baseline + 3, {'baseline': baseline, 'held': held, 'fds': held_targets}
    with socket.create_connection(address, timeout=5) as excess:
        assert excess.recv(1) == b''
    after_excess = fd_targets()
    assert after_excess == held_targets, {'held': held_targets, 'after_excess': after_excess}
    print('excess refused', flush=True)
    finish = first.makefile('rb')
    with finish:
        assert finish.read() == response
deadline = time.monotonic() + 5
while fds() != baseline or len(list((proc / 'task').iterdir())) != 1:
    assert time.monotonic() < deadline, {'baseline': baseline, 'fds': fd_targets()}
returned = fd_targets()
assert libffi_fds(returned) == runtime_fds, {'held': held_targets, 'returned': returned}
with socket.create_connection(address, timeout=5) as recovered:
    recovered.sendall(request)
    with recovered.makefile('rb') as stream:
        assert stream.read() == response
print(f'namespace differed; forwarder FD baseline={baseline} held={held} returned={baseline}; next request succeeded')
"""
    request = b"GET / HTTP/1.1\r\nHost: local.test\r\nConnection: close\r\n\r\n"
    response = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"
    with TemporaryDirectory(dir=os.environ.get("MY_AGENT_HOME"), prefix="w05-") as directory, \
            socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        path = str(Path(directory) / "proxy")
        server.bind(path)
        server.listen(2)
        server.settimeout(8)
        route = egress_broker.EgressRoute("uds", "test", "test", "public_only",
                                         socket_path=path, max_tunnels=1)
        spec = sandbox.SandboxSpec(owner_home=Path(directory), workspace=Path(directory))
        _, argv = sandbox._linux_egress_spec(
            spec, route, [sys.executable, "-I", "-S", "-B", "-c", child, os.readlink("/proc/self/ns/net")],
        )
        command = [*bwrap_args, *argv]
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            try:
                for first in (True, False):
                    conn, _ = server.accept()
                    with conn, conn.makefile("rb") as stream:
                        conn.settimeout(5)
                        assert stream.read(len(request)) == request
                        if first:
                            proc.stdin.write(b"held\n")
                            proc.stdin.flush()
                            with selectors.DefaultSelector() as ready:
                                ready.register(proc.stdout, selectors.EVENT_READ)
                                assert ready.select(6)
                            assert proc.stdout.readline() == b"excess refused\n"
                        conn.sendall(response)
                out, err = proc.communicate(timeout=8)
                assert proc.returncode == 0, err.decode()
                assert b"next request succeeded" in out
                print(out.decode().strip())
            except (OSError, AssertionError, subprocess.TimeoutExpired) as exc:
                if proc.poll() is None:
                    proc.kill()
                out, err = proc.communicate(timeout=8)
                raise AssertionError(f"native forwarder exit={proc.returncode}, stdout={out!r}, stderr={err!r}") from exc
