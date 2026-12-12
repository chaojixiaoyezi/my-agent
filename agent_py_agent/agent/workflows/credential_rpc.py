"""每次运行一个串行通道。宿主持有卡片及会话，脚本只选择本轮目标。"""
from __future__ import annotations

import base64
import hmac
import json
import secrets
import socket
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
from ..common.nofollow_fs import write_bytes_atomic_beneath
from ..user_space.task_credential_schema import credential_origin


def _error(code, message):
    return {"error_code": code, "message": message}


def _target_key(target):
    # 调度存储已补齐默认端口。URL 只按同源匹配，别名仍只匹配绑定的别名。
    text = target.strip().lower()
    return credential_origin(target) if text.startswith(("http://", "https://")) else text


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

    def serve(self, listener):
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
def credential_rpc(targets, scratch, network, effects, env):
    run = _Run(targets, scratch, network, effects)
    with tempfile.TemporaryDirectory(prefix="cr-") as root, socket.socket(socket.AF_UNIX) as listener:
        path = Path(root).resolve() / "rpc.sock"
        listener.bind(str(path))
        path.chmod(0o600)
        listener.listen(8)
        listener.settimeout(0.2)
        env.update(MY_AGENT_CREDENTIAL_RPC_SOCKET=str(path), MY_AGENT_CREDENTIAL_RPC_TOKEN=run.token)
        worker = threading.Thread(target=copy_context().run, args=(run.serve, listener), daemon=True)
        with register_cancellation_callback(run.cancel.cancel):
            worker.start()
            try:
                yield path
            finally:
                run.cancel.cancel()
                _shutdown(listener)
                listener.close()
                worker.join()
