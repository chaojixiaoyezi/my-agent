# LLM: Layer 3 Linux 转发器：在 bwrap --unshare-net 的独立网络命名空间里运行（沙箱内没有本包路径），所以必须自包含、
#   只用标准库，不得 import 本包任何模块。先在命名空间自己的回环上绑 127.0.0.1:0，把实际端口写进 HTTP(S)_PROXY 等环境变量，
#   然后 fork：子进程脱离终端会话、随父进程死亡退出，只负责把每个 TCP 连接原样接到宿主出站代理 bind 进来的 Unix socket；
#   父进程 exec 原命令，因此命令的 PID、退出码、PTY 与信号语义都不变。命名空间里没有任何其它出口：不走代理的程序直接
#   连不上（ENETUNREACH），这是 fail-closed，不是故障。改动须同步 test_egress_broker.py 与 docs/design/GATEWAY_LOCAL_TRUST.md。
# 模块用途: 把沙箱命令的代理请求从命名空间回环转发到宿主出站代理，并以原命令替换自身。
from __future__ import annotations

import errno
import os
import selectors
import signal
import socket
import sys
import threading
import time
from contextlib import suppress
from threading import BoundedSemaphore

_PRCTL_PDEATHSIG_CODE = 1  # prctl PR_SET_PDEATHSIG 操作码（协议身份，非可调数值）
# 单次转发读取的字节数。
_FORWARDER_CHUNK_BYTES = 65536
# 父进程意外先于死亡信号设置退出时，子进程轮询父进程身份的间隔（秒）；accept 瞬时错误的退避也沿用此间隔。
_FORWARDER_PARENT_POLL_SECONDS = 1.0
_PROXY_NAMES = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")
_ALL_PROXY_NAMES = ("ALL_PROXY", "all_proxy")
_CLEARED_NAMES = _ALL_PROXY_NAMES
# 表示监听 socket 本身已关闭/失效的 accept 错误码（协议身份）；其余错误码（EMFILE/ENFILE/ECONNABORTED 等）按瞬时处理。
_LISTENER_CLOSED_ERRNOS = frozenset({errno.EBADF, errno.EINVAL, errno.ENOTSOCK})


def _parse_options(argv: list[str]) -> tuple[str, list[str], int | None, tuple[str, ...]]:
    usage = "usage: egress_forwarder --uds <socket> [--max-tunnels <positive int>] [--socks5] -- <command...>"
    if len(argv) < 4 or argv[0] != "--uds" or not argv[1]:
        raise ValueError(usage)
    socket_path, tail = argv[1], argv[2:]
    max_tunnels = None
    protocols: tuple[str, ...] = ("http",)
    while tail and tail[0] != "--":
        if tail[0] == "--max-tunnels":
            if len(tail) < 2 or max_tunnels is not None:
                raise ValueError(usage)
            try:
                max_tunnels = int(tail[1])
            except ValueError:
                raise ValueError(usage) from None
            tail = tail[2:]
        elif tail[0] == "--socks5":
            protocols = ("http", "socks5")
            tail = tail[1:]
        else:
            raise ValueError(usage)
    if len(tail) < 2 or tail[0] != "--" or (max_tunnels is not None and max_tunnels <= 0):
        raise ValueError(usage)
    return socket_path, tail[1:], max_tunnels, protocols


def _parse(argv: list[str]) -> tuple[str, list[str], int | None]:
    socket_path, command, max_tunnels, _protocols = _parse_options(argv)
    return socket_path, command, max_tunnels


# LLM: 代理地址只指向命名空间自己的回环；NO_PROXY 只放行命名空间内回环（与宿主隔离），启用 socks5 时同步注入 ALL_PROXY。
# 函数用途: 生成注入原命令的代理环境。
def _proxy_environment(port: int, *, protocols: tuple[str, ...] = ("http",)) -> dict[str, str]:
    env = dict(os.environ)
    if "socks5" in protocols:
        socks_proxy = f"socks5h://127.0.0.1:{port}"
        for name in _ALL_PROXY_NAMES:
            env[name] = socks_proxy
    else:
        for name in _CLEARED_NAMES:
            env.pop(name, None)
    proxy = f"http://127.0.0.1:{port}"
    for name in _PROXY_NAMES:
        env[name] = proxy
    env["NODE_USE_ENV_PROXY"] = "1"
    env["NO_PROXY"] = env["no_proxy"] = "localhost,127.0.0.1,::1"
    return env


# LLM: 优先用 prctl(PR_SET_PDEATHSIG) 让父进程（即原命令）结束时立刻收到 SIGTERM；ctypes 不可用时退回轮询父进程身份。
# 函数用途: 尽力为转发子进程设置“父死子亡”。
def _set_parent_death_signal() -> None:
    try:
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        libc.prctl(_PRCTL_PDEATHSIG_CODE, int(signal.SIGTERM), 0, 0, 0)
    except (OSError, AttributeError, ImportError):
        return


# LLM: 半关闭按方向传递；任一端异常即整体结束，两个 socket 都由调用方关闭。
# 函数用途: 在一条已建立的连接与宿主代理 socket 之间双向搬运字节。
def _pump(client: socket.socket, upstream: socket.socket) -> None:
    selector = selectors.DefaultSelector()
    open_reads = 2
    try:
        selector.register(client, selectors.EVENT_READ, upstream)
        selector.register(upstream, selectors.EVENT_READ, client)
        while open_reads:
            for key, _events in selector.select():
                source, target = key.fileobj, key.data
                data = source.recv(_FORWARDER_CHUNK_BYTES)
                if not data:
                    selector.unregister(source)
                    open_reads -= 1
                    try:
                        target.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass
                    continue
                target.sendall(data)
    except OSError:
        return
    finally:
        selector.close()


# 线程接管客户端，Unix socket 创建失败时也会关闭客户端。
def _forward(client: socket.socket, socket_path: str) -> None:
    try:
        with client, socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as upstream:
            upstream.connect(socket_path)
            _pump(client, upstream)
    except OSError:
        pass


# LLM: 子进程脱离会话（不占 PTY、不收终端信号），标准流改到 /dev/null；父进程身份变化即退出，避免孤儿。
# 函数用途: 转发子进程主循环。
def _serve(listener: socket.socket, socket_path: str, parent: int, *, max_tunnels: int | None = None) -> None:
    os.setsid()
    devnull = os.open(os.devnull, os.O_RDWR)
    try:
        for fd in (0, 1, 2):
            os.dup2(devnull, fd)
    finally:
        if devnull > 2:
            os.close(devnull)
    _set_parent_death_signal()
    signal.signal(signal.SIGTERM, lambda *_args: os._exit(0))
    if os.getppid() != parent:
        return
    _accept_loop(listener, socket_path, parent, max_tunnels=max_tunnels)


# LLM: 单个连接的失败只影响该连接：转发线程起不来时只关闭该客户端；accept 的瞬时错误（EMFILE/ENFILE/ECONNABORTED 等）
#   按父进程轮询间隔退避后继续并复查父进程身份；只有监听 socket 真正关闭或父进程身份变化才结束循环，否则命令还在运行、
#   转发器却已退出，之后每个代理连接都会被拒。不做 setsid/dup2，可在进程内测试。
# 函数用途: 转发子进程的接受循环。
def _accept_loop(
    listener: socket.socket, socket_path: str, parent: int, *, max_tunnels: int | None = None,
) -> None:
    # 直接使用旧 argv 时无宿主预算，用标准库的单槽默认值维持转发。
    slots = BoundedSemaphore() if max_tunnels is None else BoundedSemaphore(max_tunnels)

    def forward_reserved(client: socket.socket) -> None:
        try:
            _forward(client, socket_path)
        finally:
            slots.release()

    listener.settimeout(_FORWARDER_PARENT_POLL_SECONDS)
    while True:
        try:
            client, _address = listener.accept()
        except TimeoutError:
            if os.getppid() != parent:
                return
            continue
        except OSError as exc:
            if listener.fileno() == -1 or exc.errno in _LISTENER_CLOSED_ERRNOS:
                return
            time.sleep(_FORWARDER_PARENT_POLL_SECONDS)
            if os.getppid() != parent:
                return
            continue
        if not slots.acquire(blocking=False):
            with suppress(OSError):
                client.close()
            continue
        try:
            client.settimeout(None)
            threading.Thread(target=forward_reserved, args=(client,), daemon=True).start()
        except (OSError, RuntimeError):
            with suppress(OSError):
                client.close()
            slots.release()


# 函数用途: 入口：绑定回环端口、fork 出转发子进程，再用注入代理环境的原命令替换当前进程。
def main(argv: list[str]) -> int:
    try:
        socket_path, command, max_tunnels, protocols = _parse_options(argv)
    except ValueError as exc:
        print(f"egress forwarder: {exc}", file=sys.stderr)
        return 2
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(socket.SOMAXCONN)
    env = _proxy_environment(listener.getsockname()[1], protocols=protocols)
    parent = os.getpid()
    child = os.fork()
    if child == 0:
        try:
            _serve(listener, socket_path, parent, max_tunnels=max_tunnels)
        finally:
            os._exit(0)
    listener.close()
    try:
        os.execvpe(command[0], command, env)
    except OSError as exc:
        print(f"egress forwarder: cannot execute {command[0]!r}: {exc.strerror}", file=sys.stderr)
        return 127
    return 127


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
