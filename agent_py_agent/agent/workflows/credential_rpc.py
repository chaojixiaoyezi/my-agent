"""每次运行一个串行通道。宿主持有卡片及会话，脚本只选择本轮目标。"""
from __future__ import annotations

import base64
import hmac
import json
import os
import secrets
import shutil
import socket
import struct
import sys
import tempfile
import threading
from contextlib import contextmanager, suppress
from contextvars import copy_context
from pathlib import Path

from ..common.cancellation import (
    CancellationToken,
    bind_cancellation_token,
    register_cancellation_callback,
)
from ..common.nofollow_fs import unlink_file_beneath, write_bytes_atomic_beneath
from ..user_space.task_credential_schema import credential_origin


def _error(code, message):
    return {"error_code": code, "message": message}


def _target_key(target):
    # 调度存储已补齐默认端口。URL 只按同源匹配，别名仍只匹配绑定的别名。
    text = target.strip().lower()
    return credential_origin(target) if text.startswith(("http://", "https://")) else text


def _run_peer(conn, root_pid):
    # PID 只取内核的连接对端。启动器已用新会话隔开各轮，bwrap 还会另建会话。
    try:
        if sys.platform == "darwin":
            # Python 的 Darwin socket 模块未导出 SOL_LOCAL / LOCAL_PEERPID。
            pid = conn.getsockopt(0, 2)
        elif sys.platform == "linux":
            pid, _, _ = struct.unpack("iII", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        else:
            return False
        if pid <= 0 or root_pid <= 0:
            return False
        if os.getpgid(pid) == root_pid:
            return True
        # 只追溯这个连接的祖先，不扫描进程表，缺失或过深均拒绝。
        for _ in range(64):
            if pid == root_pid:
                return True
            if pid <= 1:
                return False
            if sys.platform == "darwin":
                from ..tooling.process_registry import _darwin_kernel_process_record

                record = _darwin_kernel_process_record(pid)
                if record is None:
                    return False
                pid = record[0].kp_eproc.e_ppid
            else:
                stat = Path(f"/proc/{pid}/stat").read_bytes()
                pid = int(stat.rsplit(b")", 1)[1].split()[1])
    except (OSError, IndexError, ValueError, struct.error):
        return False
    return False


class _Run:
    def __init__(self, targets, scratch, network, effects):
        self.targets = {
            _target_key(key): (lease, material, lease.credential_use.script_http_handler())
            for key, (lease, material) in targets.items()
        }
        self.scratch = scratch
        self.network = network
        self.effects = effects
        self.token = secrets.token_hex(32)
        self.cancel = CancellationToken()
        self.remaining = 16 << 20

    def dispatch(self, call):
        token = call.get("token")
        if not isinstance(token, str) or not hmac.compare_digest(token.encode(), self.token.encode()):
            return _error("CREDENTIAL_NOT_AUTHORIZED", "本轮凭证无效，未发送。请使用本轮 SDK。")
        if call.get("op") != "http":
            return _error("TOOL_INVALID_ARGUMENTS", '未发送。请使用 op="http"。')
        target = self.targets.get(_target_key(call.get("target")))
        if target is None:
            return _error("CREDENTIAL_BINDING_INVALID", "目标未绑定，未发送。请用 credentials 中的 URL 或别名。")
        lease, material, invoke = target
        reply = invoke(call, lease, material, network=self.network, effects=self.effects, cancel=self.cancel)
        if "error_code" in reply:
            return reply
        # SDK 按 2 MiB 分帧。按实际 JSON 转义开销计量，给正文和固定字段留出余量。
        remaining = 1 << 20
        for chunk in json.JSONEncoder().iterencode(reply["headers"]):
            remaining -= len(chunk)
            if remaining < 0:
                return _error("CREDENTIAL_RESPONSE_HEADERS_TOO_LARGE",
                              "请求已发送，响应头编码后超过 1 MiB。请先核对结果，再请服务方精简响应头。")
        body = reply.pop("body")
        if len(body) <= 65536:
            reply["body"] = base64.b64encode(body).decode("ascii")
        elif len(body) > self.remaining:
            return _error("ARTIFACT_TOO_LARGE", "请求已发送，本轮下载累计超过 16 MiB。请分页或分次读取。")
        else:
            name = "response-" + secrets.token_hex(16)
            self.cancel.raise_if_cancelled()
            write_bytes_atomic_beneath(self.scratch, (name,), body, durable=False)
            self.remaining -= len(body)
            reply.update(body=None, body_path=str(self.scratch / name))
        return reply

    def serve(self, listener, root_pid):
        with bind_cancellation_token(self.cancel):
            while not self.cancel.cancelled:
                try:
                    conn, _ = listener.accept()
                except TimeoutError:
                    continue
                except OSError:
                    return
                with conn, self.cancel.register_callback(lambda: _shutdown(conn)):
                    conn.settimeout(3)
                    if not _run_peer(conn, root_pid):
                        reply = _error("CREDENTIAL_NOT_AUTHORIZED", "连接不属于本轮，未发送。请在本轮脚本内使用 SDK。")
                        with suppress(OSError):
                            conn.sendall(json.dumps(reply).encode() + b"\n")
                        continue
                    try:
                        with conn.makefile("rb") as stream:
                            line = stream.readline(2 << 20)
                        if not line.endswith(b"\n"):
                            raise ValueError
                        self.cancel.raise_if_cancelled()
                        reply = self.dispatch(json.loads(line))
                    except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
                        reply = _error("TOOL_INVALID_ARGUMENTS", "请求格式无效。请核对目标、方法、路径、请求头和文本正文。")
                    except Exception as exc:
                        reply = _error("CREDENTIAL_RPC_FAILED",
                                       f"宿主请求中断（{type(exc).__name__}），请先核对结果，勿重复提交。")
                    with suppress(OSError):
                        conn.sendall(json.dumps(reply).encode() + b"\n")


def _shutdown(sock):
    with suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)


@contextmanager
def _token_file(scratch, token):
    name = ".rpc-" + secrets.token_hex(12)
    write_bytes_atomic_beneath(scratch, (name,), token.encode("ascii"), file_mode=0o600, durable=False)
    try:
        yield scratch / name
    finally:
        unlink_file_beneath(scratch, (name,))


@contextmanager
def _socket_directory():
    if sys.platform != "linux":
        with tempfile.TemporaryDirectory(prefix="cr-") as root:
            yield Path(root)
        return

    # bwrap 会重挂 /tmp；与出站代理共用选址，避免在持久用户临时区留下挂载点。
    from ..attempt.egress_broker import EgressUnavailable, _default_socket_root
    from ..attempt.sandbox import SandboxUnavailableError

    try:
        directory = _default_socket_root()
    except EgressUnavailable as exc:
        refusal = SandboxUnavailableError(f"SANDBOX_UNAVAILABLE: {exc.reason}")
        refusal.inner_code = exc.reason
        refusal.next_action = "脚本未启动。请恢复宿主 /dev/shm 或 XDG_RUNTIME_DIR 的写入权限后重试。"
        raise refusal from exc
    try:
        yield directory
    finally:
        shutil.rmtree(directory)


@contextmanager
def credential_rpc(targets, scratch, network, effects, env):
    run = _Run(targets, scratch, network, effects)
    with _socket_directory() as root, socket.socket(socket.AF_UNIX) as listener:
        path = root.resolve() / "rpc.sock"
        listener.bind(str(path))
        path.chmod(0o600)
        listener.listen(8)
        listener.settimeout(0.2)
        worker = None

        def start(root_pid):
            # 先监听，Popen 返回后才开始 accept，避免快速子进程抢在身份绑定前发起首请求。
            nonlocal worker
            worker = threading.Thread(target=copy_context().run, args=(run.serve, listener, root_pid), daemon=True)
            worker.start()
            return run.cancel.cancel

        with _token_file(scratch, run.token) as token_file, register_cancellation_callback(run.cancel.cancel):
            env.update(MY_AGENT_CREDENTIAL_RPC_SOCKET=str(path), MY_AGENT_CREDENTIAL_RPC_TOKEN_FILE=str(token_file))
            try:
                yield path, start
            finally:
                run.cancel.cancel()
                _shutdown(listener)
                listener.close()
                if worker is not None and worker.ident is not None:
                    worker.join()
