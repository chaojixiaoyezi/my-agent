"""G209 全部 42 个斜杠命令端到端验证夹具（真实 Gateway + 真实 FeishuAdapter + 真实终端客户端路径）。

同时兼容新版（g209-all-slash）与线上基线版（g172-old），运行于测试机内存盘 /dev/shm，
不修改产品代码，不切回旧文件布局，不访问真实飞书、真实模型或真实网络。
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import agent_py_agent
from agent_py_agent.agent.command_catalog import COMMAND_CATALOG
from agent_py_agent.agent.user_space.admin_password import admin_password_status, set_admin_password
from agent_py_agent.tests.support.ci_authenticated_gateway import authenticated_headers

BOT_OPEN_ID = "ou_g209_bot"
ADMIN_FEISHU_ID = "ou_g209_admin"
USER_FEISHU_ID = "ou_g209_user"
ADMIN_CHAT_ID = "oc_g209_p2p_admin"
USER_CHAT_ID = "oc_g209_p2p_user"
GROUP_CHAT_ID = "oc_g209_group_1"
LOCAL_USER_ID = "local-agent"
LOCAL_CHANNEL = "chat"
ADMIN_PASS = "G209-Admin-Pass!88"
FEISHU_APP_ID = "cli_g209_test_app"
FEISHU_APP_SECRET = "sec_g209_test_secret"


def enumerate_slash_commands() -> list[str]:
    """程序化枚举全部公开斜杠命令名（与 compare_public_surface.py 同源）。"""
    return sorted(spec.name for spec in COMMAND_CATALOG)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextlib.contextmanager
def memory_disk_dir(fallback: Path, prefix: str = "g209_slash_"):
    shm = Path("/dev/shm")
    if shm.is_dir() and os.access(shm, os.W_OK | os.X_OK):
        run_dir = shm / f"{prefix}{os.getpid()}_{uuid.uuid4().hex[:8]}"
        run_dir.mkdir(parents=True, exist_ok=True)
        try:
            yield run_dir
        finally:
            shutil.rmtree(run_dir, ignore_errors=True)
        return
    run_dir = fallback / f"{prefix}{uuid.uuid4().hex[:8]}"
    run_dir.mkdir(parents=True, exist_ok=True)
    yield run_dir


def wait_until(
    predicate: Callable[[], Any],
    *,
    timeout: float = 30.0,
    interval: float = 0.03,
    desc: str = "condition",
) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        val = predicate()
        if val:
            return val
        time.sleep(interval)
    raise AssertionError(f"等待 {timeout}s 后未满足条件：{desc}")


def extract_feishu_text(msg_type: str, content_raw: Any) -> str:
    if isinstance(content_raw, str):
        try:
            obj = json.loads(content_raw)
        except ValueError:
            return content_raw
    elif isinstance(content_raw, dict):
        obj = content_raw
    else:
        return str(content_raw or "")
    if msg_type == "text":
        return str(obj.get("text") or "")
    if msg_type == "post":
        zh = obj.get("zh_cn") or obj.get("en_us") or obj
        rows = zh.get("content") if isinstance(zh, dict) else []
        lines: list[str] = []
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, list):
                    lines.append("".join(str(c.get("text") or "") for c in row if isinstance(c, dict)))
        return "\n".join(lines)
    if msg_type == "interactive":
        return json.dumps(obj, ensure_ascii=False, sort_keys=True)
    return json.dumps(obj, ensure_ascii=False, sort_keys=True)


class G209FakeFeishuServer:
    """本地回环假飞书服务端，记录全部出站消息与编辑。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.events: list[dict[str, Any]] = []
        self._seq = 0
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def origin(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{self._server.server_port}"

    def snapshot_events(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(e) for e in self.events]

    def event_count(self) -> int:
        with self._lock:
            return len(self.events)

    def wait_for_reply(self, reply_to: str, *, since_seq: int = 0, timeout: float = 25.0) -> dict[str, Any]:
        def _check() -> dict[str, Any] | None:
            for e in self.snapshot_events():
                if e["seq"] <= since_seq:
                    continue
                if e["op"] in ("send", "reply", "edit", "patch"):
                    if e.get("reply_to") == reply_to or e["op"] == "send":
                        txt = str(e.get("text") or "").strip()
                        if txt and txt not in ("思考中...", "处理中...", "正在处理…", "正在思考…"):
                            return e
            return None

        return wait_until(_check, timeout=timeout, desc=f"feishu reply to {reply_to}")

    def wait_for_reply_containing(self, needle: str, *, since_seq: int = 0, timeout: float = 25.0) -> dict[str, Any]:
        def _check() -> dict[str, Any] | None:
            for e in self.snapshot_events():
                if e["seq"] <= since_seq:
                    continue
                if e["op"] in ("send", "reply", "edit", "patch") and needle in str(e.get("text") or ""):
                    return e
            return None

        return wait_until(_check, timeout=timeout, desc=f"feishu reply containing {needle!r}")

    def _next_id(self, prefix: str) -> str:
        with self._lock:
            self._seq += 1
            return f"{prefix}_{self._seq:04d}"

    def _record(self, ev: dict[str, Any]) -> None:
        with self._lock:
            ev["seq"] = len(self.events) + 1
            ev["at"] = round(time.monotonic(), 4)
            self.events.append(ev)

    def start(self) -> None:
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def _send_json(self, payload: dict[str, Any], status: int = 200) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                    self.wfile.write(body)

            def _read(self) -> bytes:
                n = int(self.headers.get("Content-Length") or "0")
                return self.rfile.read(n) if n > 0 else b""

            def do_POST(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                raw = self._read()
                if path == "/open-apis/auth/v3/tenant_access_token/internal":
                    self._send_json({"code": 0, "msg": "ok", "tenant_access_token": "t-g209", "expire": 7200})
                    return
                if path == "/open-apis/im/v1/messages":
                    data = json.loads(raw.decode("utf-8"))
                    mid = outer._next_id("om_out")
                    mt = str(data.get("msg_type") or "")
                    c = data.get("content") or ""
                    outer._record({
                        "op": "send",
                        "message_id": mid,
                        "receive_id": str(data.get("receive_id") or ""),
                        "msg_type": mt,
                        "text": extract_feishu_text(mt, c),
                    })
                    self._send_json({"code": 0, "msg": "ok", "data": {"message_id": mid}})
                    return
                m_rep = re.fullmatch(r"/open-apis/im/v1/messages/([^/]+)/reply", path)
                if m_rep:
                    reply_to = urllib.parse.unquote(m_rep.group(1))
                    data = json.loads(raw.decode("utf-8"))
                    mid = outer._next_id("om_out")
                    mt = str(data.get("msg_type") or "")
                    c = data.get("content") or ""
                    outer._record({
                        "op": "reply",
                        "message_id": mid,
                        "reply_to": reply_to,
                        "msg_type": mt,
                        "text": extract_feishu_text(mt, c),
                    })
                    self._send_json({"code": 0, "msg": "ok", "data": {"message_id": mid}})
                    return
                m_rx = re.fullmatch(r"/open-apis/im/v1/messages/([^/]+)/reactions", path)
                if m_rx:
                    rid = outer._next_id("rx")
                    self._send_json({"code": 0, "msg": "ok", "data": {"reaction_id": rid}})
                    return
                self._send_json({"code": 404, "msg": f"unhandled POST {path}"}, status=404)

            def do_PUT(self) -> None:  # noqa: N802
                self._handle_edit("edit")

            def do_PATCH(self) -> None:  # noqa: N802
                self._handle_edit("patch")

            def _handle_edit(self, op: str) -> None:
                parsed = urllib.parse.urlparse(self.path)
                raw = self._read()
                m_msg = re.fullmatch(r"/open-apis/im/v1/messages/([^/]+)", parsed.path)
                if m_msg:
                    mid = urllib.parse.unquote(m_msg.group(1))
                    data = json.loads(raw.decode("utf-8"))
                    mt = str(data.get("msg_type") or ("interactive" if op == "patch" else "text"))
                    c = data.get("content") or ""
                    outer._record({"op": op, "message_id": mid, "msg_type": mt, "text": extract_feishu_text(mt, c)})
                    self._send_json({"code": 0, "msg": "ok", "data": {"message_id": mid}})
                    return
                self._send_json({"code": 404, "msg": f"unhandled {op}"}, status=404)

            def do_DELETE(self) -> None:  # noqa: N802
                self._send_json({"code": 0, "msg": "ok"})

            def do_GET(self) -> None:  # noqa: N802
                path = urllib.parse.urlparse(self.path).path
                if path == "/open-apis/bot/v3/info":
                    self._send_json({"code": 0, "msg": "ok", "bot": {"open_id": BOT_OPEN_ID, "app_name": "G209Bot"}})
                    return
                m_user = re.fullmatch(r"/open-apis/contact/v3/users/([^/]+)", path)
                if m_user:
                    uid = urllib.parse.unquote(m_user.group(1))
                    names = {ADMIN_FEISHU_ID: "测试管理员", USER_FEISHU_ID: "普通飞书用户"}
                    if uid in names:
                        self._send_json({"code": 0, "msg": "ok", "data": {"user": {"open_id": uid, "name": names[uid]}}})
                        return
                m_chat = re.fullmatch(r"/open-apis/im/v1/chats/([^/]+)", path)
                if m_chat:
                    cid = urllib.parse.unquote(m_chat.group(1))
                    if cid == GROUP_CHAT_ID:
                        self._send_json({"code": 0, "msg": "ok", "data": {"chat_id": cid, "name": "G209测试群"}})
                        return
                self._send_json({"code": 404, "msg": f"unhandled GET {path}"}, status=404)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        self._thread.start()

    def close(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None


_PROBE_RE = re.compile(
    r"Call\s+(my_agent_capability_probe|my_agent_unlisted_probe_[0-9a-f]+)\s+exactly\s+once\s+with\s+nonce\s+([0-9a-f]+)"
)
_PROBE_ARGS_RE = re.compile(r"Pass these exact arguments:\s*(\{.*\})\.\s*Do not answer in prose\.")


def _last_user_text(messages: list[dict[str, Any]]) -> str:
    for msg in reversed(messages):
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        c = msg.get("content")
        if isinstance(c, str):
            return c
        if isinstance(c, list):
            return "\n".join(str(b.get("text") or "") for b in c if isinstance(b, dict) and b.get("type") == "text")
    return ""


class G209MockLLMServer:
    """本地回环 OpenAI 兼容假模型，支持普通对话、慢速阻塞回合（用于运行态命令测试）与能力探测。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.calls: list[dict[str, Any]] = []
        self._slow_gate: threading.Event | None = None
        self._slow_entered = threading.Event()
        self._stop_event = threading.Event()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def api_base(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{self._server.server_port}/v1"

    def arm_slow_gate(self) -> threading.Event:
        ev = threading.Event()
        with self._lock:
            self._slow_gate = ev
            self._slow_entered.clear()
        return ev

    def wait_slow_entered(self, timeout: float = 20.0) -> bool:
        return self._slow_entered.wait(timeout=timeout)

    def clear_slow_gate(self) -> None:
        with self._lock:
            if self._slow_gate is not None:
                self._slow_gate.set()
            self._slow_gate = None

    def start(self) -> None:
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                n = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(n) if n > 0 else b"{}"
                payload = json.loads(raw.decode("utf-8", errors="replace") or "{}")
                msgs = payload.get("messages") or []
                last_u = _last_user_text(msgs)

                # 1. 能力探针
                m = _PROBE_RE.search(last_u)
                if m:
                    tname, nonce = m.group(1), m.group(2)
                    args_str = json.dumps({"nonce": nonce})
                    ma = _PROBE_ARGS_RE.search(last_u)
                    if ma:
                        args_str = ma.group(1)
                    self._send_reply(
                        payload,
                        0,
                        tool_calls=[{"id": f"call_p_{nonce[:8]}", "name": tname, "arguments": args_str}],
                    )
                    return

                with outer._lock:
                    idx = len(outer.calls) + 1
                    outer.calls.append({"index": idx, "last_user": last_u, "stream": bool(payload.get("stream"))})
                    gate = outer._slow_gate

                all_user_text = "\n".join(
                    str(m.get("content") or "") for m in msgs if isinstance(m, dict) and m.get("role") == "user"
                )
                if gate is not None and ("G209_SLOW_TURN" in last_u or "G209_SLOW_TURN" in all_user_text):
                    outer._slow_entered.set()
                    gate.wait(timeout=15.0)

                if "G209_LONG_REPLY" in last_u or "G209_LONG_REPLY" in all_user_text:
                    reply = "G209_LONG_START " + ("长文本段落验证折叠与展开功能。" * 180) + " G209_LONG_END"
                else:
                    snippet = last_u.strip().splitlines()[-1][:60] if last_u.strip() else f"turn_{idx}"
                    reply = f"G209_OK[{idx}]: {snippet}"
                self._send_reply(payload, idx, content=reply)

            def _send_reply(
                self,
                payload: dict[str, Any],
                idx: int,
                *,
                content: str = "",
                tool_calls: list[dict[str, Any]] | None = None,
            ) -> None:
                usage = {"prompt_tokens": 24, "completion_tokens": 12, "total_tokens": 36}
                if payload.get("stream"):
                    chunks: list[dict[str, Any]] = []
                    if tool_calls:
                        for i, tc in enumerate(tool_calls):
                            chunks.append({
                                "id": f"chatcmpl-g209-{idx}",
                                "object": "chat.completion.chunk",
                                "choices": [{
                                    "index": 0,
                                    "delta": {
                                        "role": "assistant",
                                        "tool_calls": [{
                                            "index": i,
                                            "id": tc["id"],
                                            "type": "function",
                                            "function": {"name": tc["name"], "arguments": tc["arguments"]},
                                        }],
                                    },
                                    "finish_reason": None,
                                }],
                            })
                        chunks.append({
                            "id": f"chatcmpl-g209-{idx}",
                            "object": "chat.completion.chunk",
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                            "usage": usage,
                        })
                    else:
                        chunks.append({
                            "id": f"chatcmpl-g209-{idx}",
                            "object": "chat.completion.chunk",
                            "choices": [{"index": 0, "delta": {"role": "assistant", "content": content}, "finish_reason": None}],
                        })
                        chunks.append({
                            "id": f"chatcmpl-g209-{idx}",
                            "object": "chat.completion.chunk",
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                            "usage": usage,
                        })
                    raw = b"".join(f"data: {json.dumps(c, ensure_ascii=False)}\n\n".encode() for c in chunks) + b"data: [DONE]\n\n"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                        self.wfile.write(raw)
                    return

                msg: dict[str, Any] = {"role": "assistant"}
                finish = "stop"
                if tool_calls:
                    msg["content"] = None
                    msg["tool_calls"] = [
                        {"id": tc["id"], "type": "function", "function": {"name": tc["name"], "arguments": tc["arguments"]}}
                        for tc in tool_calls
                    ]
                    finish = "tool_calls"
                else:
                    msg["content"] = content
                raw = json.dumps({
                    "id": f"chatcmpl-g209-{idx}",
                    "object": "chat.completion",
                    "choices": [{"index": 0, "message": msg, "finish_reason": finish}],
                    "usage": usage,
                }, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                    self.wfile.write(raw)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        self._thread.start()

    def close(self) -> None:
        self._stop_event.set()
        self.clear_slow_gate()
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None


_SITECUSTOMIZE_TEMPLATE = r'''
import json
import os
import threading
from pathlib import Path

_API_ORIGIN = os.environ.get("G209_FAKE_FEISHU_ORIGIN", "").strip()
_INBOX_DIR = os.environ.get("G209_FAKE_FEISHU_INBOX", "").strip()
_DISPATCHED_DIR = os.environ.get("G209_FAKE_FEISHU_DISPATCHED", "").strip()
_ADAPTER_READY = os.environ.get("G209_ADAPTER_READY_FILE", "").strip()

if _API_ORIGIN:
    _API_BASE = f"{_API_ORIGIN}/open-apis"
    import agent_py_agent.agent.adapter.feishu as _feishu_mod
    import agent_py_agent.agent.adapter.feishu_card as _feishu_card_mod
    import agent_py_agent.agent.adapter.feishu_cloud as _feishu_cloud_mod
    import agent_py_agent.agent.adapter.feishu_profile as _feishu_profile_mod
    import agent_py_agent.agent.adapter.feishu_typing as _feishu_typing_mod

    _feishu_card_mod._API_BASE = _API_BASE
    _feishu_profile_mod._OPEN_BASE = {"feishu": _API_ORIGIN, "lark": _API_ORIGIN}
    _feishu_mod._FEIHSU_API_BASE = _API_BASE
    _feishu_typing_mod._FEISHU_API_BASE = _API_BASE
    _feishu_cloud_mod.API_BASE = _API_BASE

    if _INBOX_DIR:
        def _fake_start_long_connection(self) -> None:
            inbox = Path(_INBOX_DIR)
            dispatched = Path(_DISPATCHED_DIR)
            inbox.mkdir(parents=True, exist_ok=True)
            dispatched.mkdir(parents=True, exist_ok=True)

            def _poll() -> None:
                if _ADAPTER_READY:
                    p = Path(_ADAPTER_READY)
                    p.parent.mkdir(parents=True, exist_ok=True)
                    tmp = p.with_suffix(".tmp")
                    tmp.write_text(str(os.getpid()), encoding="utf-8")
                    tmp.replace(p)
                while not self._stop_event.is_set():
                    try:
                        files = sorted(
                            f for f in inbox.iterdir()
                            if f.is_file() and f.suffix == ".json" and not f.name.startswith(".")
                        )
                    except OSError:
                        files = []
                    for fpath in files:
                        if self._stop_event.is_set():
                            return
                        try:
                            payload = json.loads(fpath.read_text(encoding="utf-8"))
                        except (OSError, ValueError):
                            continue
                        disp = self._handle_feishu_event(payload)
                        if getattr(disp, "status", "") != "retryable":
                            try:
                                fpath.replace(dispatched / fpath.name)
                            except OSError:
                                pass
                        else:
                            break
                    self._stop_event.wait(0.02)

            self._ws_thread = threading.Thread(target=_poll, name="g209-feishu-inbox", daemon=True)
            self._ws_thread.start()

        _feishu_mod.FeishuAdapter._start_long_connection = _fake_start_long_connection
'''


@dataclass
class G209SlashHarness:
    root: Path
    mock_llm: G209MockLLMServer
    fake_feishu: G209FakeFeishuServer
    port: int = field(default_factory=_free_port)
    gateway_proc: subprocess.Popen[bytes] | None = None
    adapter_proc: subprocess.Popen[bytes] | None = None
    _gw_log: Any = None
    _ad_log: Any = None
    gw_run_index: int = 0
    ad_run_index: int = 0
    event_seq: int = 0

    @property
    def agent_home(self) -> Path:
        return self.root / "owners" / "local" / "g209_home"

    @property
    def proc_home(self) -> Path:
        return self.root / "proc_home"

    @property
    def workspace_dir(self) -> Path:
        return self.root / "workspace"

    @property
    def inbox_dir(self) -> Path:
        return self.root / "fake_feishu" / "inbox"

    @property
    def dispatched_dir(self) -> Path:
        return self.root / "fake_feishu" / "dispatched"

    @property
    def config_path(self) -> Path:
        return self.root / "agent.yaml"

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def prepare(self) -> None:
        self.agent_home.mkdir(parents=True, exist_ok=True)
        self.proc_home.mkdir(parents=True, exist_ok=True)
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        self.inbox_dir.mkdir(parents=True, exist_ok=True)
        self.dispatched_dir.mkdir(parents=True, exist_ok=True)
        cfg_map: dict[str, Any] = {
            "gateway_port": self.port,
            "gateway_bind_host": "127.0.0.1",
            "my_agent_home": str(self.agent_home),
            "workspace_root": str(self.workspace_dir),
            "model_backend": "openai_compatible",
            "model_name": "g209-mock-model",
            "api_base": self.mock_llm.api_base,
            "api_key": "g209-test-key",
            "model_context_window_tokens": 96000,
            "enable_self_learning": False,
            "enable_plugins": False,
            "business_spaces_enabled": False,
            "enable_tools": True,
            "enable_decision_model": False,
            "home_context_enabled": False,
            "memory_curator_enabled": False,
            "gateway_per_user_owner_scoping": True,
            "gateway_user_inflight_limit": 4,
            "gateway_max_workers": 4,
            "feishu_app_id": FEISHU_APP_ID,
            "feishu_app_secret": FEISHU_APP_SECRET,
            "feishu_connection_mode": "long_connection",
            "feishu_session_lock_enabled": False,
            "admin_channel_identity_enabled": True,
            "im_progress_cards_enabled": False,
        }
        lines = [f"{k}: {json.dumps(v, ensure_ascii=False)}" for k, v in cfg_map.items()]
        self.config_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        if not admin_password_status(self.agent_home).get("configured"):
            set_admin_password(self.agent_home, ADMIN_PASS)

    def _site_dir(self, name: str) -> Path:
        d = self.root / f"_site_{name}"
        d.mkdir(parents=True, exist_ok=True)
        (d / "sitecustomize.py").write_text(_SITECUSTOMIZE_TEMPLATE, encoding="utf-8")
        return d

    def _base_env(self, extra_py_paths: list[str] | None = None) -> dict[str, str]:
        repo_root = str(Path(agent_py_agent.__file__).resolve().parents[1])
        py_paths = [*(extra_py_paths or []), repo_root]
        existing_pp = os.environ.get("PYTHONPATH", "")
        if existing_pp:
            py_paths.append(existing_pp)
        env = {
            k: os.environ[k]
            for k in ("PATH", "LANG", "LC_ALL", "PYTHON_GIL", "PYTHONDONTWRITEBYTECODE")
            if k in os.environ
        }
        env["PYTHONPATH"] = os.pathsep.join(py_paths)
        env["HOME"] = str(self.proc_home)
        env["MY_AGENT_HOME"] = str(self.agent_home)
        env["MY_AGENT_CONFIG"] = str(self.config_path)
        env["TMPDIR"] = str(self.root)
        env["PYTHONNOUSERSITE"] = "1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["G209_FAKE_FEISHU_ORIGIN"] = self.fake_feishu.origin
        env.pop("MY_AGENT_HOSTING_GATEWAY_PID", None)
        return env

    def _python_cmd(self, *args: str) -> list[str]:
        gil = ("-X", "gil=0") if getattr(sys, "_is_gil_enabled", lambda: True)() is False else ()
        return [sys.executable, *gil, "-m", "agent_py_agent", "--config", str(self.config_path), *args]

    def start_gateway(self) -> None:
        self.prepare()
        self.gw_run_index += 1
        site = self._site_dir(f"gw_{self.gw_run_index}")
        env = self._base_env(extra_py_paths=[str(site)])
        log_path = self.root / f"gateway_run_{self.gw_run_index}.log"
        self._gw_log = log_path.open("wb")
        self.gateway_proc = subprocess.Popen(
            self._python_cmd("gateway", "run"),
            cwd=self.workspace_dir,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=self._gw_log,
            stderr=subprocess.STDOUT,
            close_fds=True,
            start_new_session=True,
        )
        self._wait_gateway_ready()
        if self.gw_run_index == 1:
            self._configure_shared_model()

    def _wait_gateway_ready(self, *, timeout: float = 90.0) -> None:
        assert self.gateway_proc is not None
        pid = self.gateway_proc.pid

        def _check() -> Any:
            assert self.gateway_proc is not None
            if self.gateway_proc.poll() is not None:
                log_path = self.root / f"gateway_run_{self.gw_run_index}.log"
                tail = log_path.read_text(encoding="utf-8", errors="replace")[-2000:] if log_path.exists() else ""
                raise AssertionError(f"Gateway 提前退出 (code={self.gateway_proc.returncode})\n{tail}")
            try:
                with urllib.request.urlopen(f"{self.base_url}/status", timeout=1.5) as resp:
                    if resp.status == 200:
                        data = json.loads(resp.read().decode("utf-8"))
                        if data.get("status") == "running" and data.get("pid") == pid:
                            return data
            except OSError:
                return None
            return None

        wait_until(_check, timeout=timeout, interval=0.08, desc=f"gateway pid={pid} running")

    def _configure_shared_model(self) -> None:
        pid1 = "20900001-1111-4111-8111-111111111111"
        profile = {
            "model_backend": "openai_compatible",
            "model_name": "g209-mock-model",
            "api_base": self.mock_llm.api_base,
            "api_key": "g209-test-key",
            "model_context_window_tokens": 96000,
        }
        st1, b1 = self.post_json("/client/models", {"operation": "add", "conversation_id": "conv-boot", "profile_id": pid1, "profile": profile})
        assert st1 == 200 and b1.get("ok") is True, f"model add failed: {st1} {b1}"
        st2, b2 = self.post_json("/client/models", {"operation": "set_default", "conversation_id": "conv-boot", "profile_id": pid1})
        assert st2 == 200 and b2.get("ok") is True, f"model set_default failed: {st2} {b2}"
        st3, b3 = self.post_json("/client/models", {"operation": "set_shared", "conversation_id": "conv-boot", "profile_id": pid1, "enabled": True})
        assert st3 == 200 and b3.get("ok") is True, f"model set_shared failed: {st3} {b3}"
        st4, b4 = self.post_json("/client/models", {"operation": "set_initial", "conversation_id": "conv-boot", "profile_id": pid1})
        assert st4 == 200 and b4.get("ok") is True, f"model set_initial failed: {st4} {b4}"

    def start_adapter(self) -> None:
        self.prepare()
        self.ad_run_index += 1
        site = self._site_dir(f"ad_{self.ad_run_index}")
        ready_file = self.root / f"adapter_ready_{self.ad_run_index}.pid"
        ready_file.unlink(missing_ok=True)
        env = self._base_env(extra_py_paths=[str(site)])
        env["G209_FAKE_FEISHU_INBOX"] = str(self.inbox_dir)
        env["G209_FAKE_FEISHU_DISPATCHED"] = str(self.dispatched_dir)
        env["G209_ADAPTER_READY_FILE"] = str(ready_file)
        log_path = self.root / f"adapter_run_{self.ad_run_index}.log"
        self._ad_log = log_path.open("wb")
        self.adapter_proc = subprocess.Popen(
            self._python_cmd("adapter", "start", "--channel", "feishu"),
            cwd=self.workspace_dir,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=self._ad_log,
            stderr=subprocess.STDOUT,
            close_fds=True,
            start_new_session=True,
        )

        def _ready() -> bool:
            assert self.adapter_proc is not None
            if self.adapter_proc.poll() is not None:
                tail = log_path.read_text(encoding="utf-8", errors="replace")[-2000:] if log_path.exists() else ""
                raise AssertionError(f"Adapter 提前退出 (code={self.adapter_proc.returncode})\n{tail}")
            return ready_file.is_file() and ready_file.stat().st_size > 0

        wait_until(_ready, timeout=60.0, desc=f"adapter run {self.ad_run_index} ready")

    def restart_gateway(self) -> None:
        self._stop_proc("gateway_proc", "_gw_log")
        self.start_gateway()

    def _stop_proc(self, proc_attr: str, log_attr: str) -> None:
        proc = getattr(self, proc_attr)
        if proc is not None:
            pid = proc.pid
            if proc.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.send_signal(signal.SIGTERM)
                try:
                    proc.wait(timeout=10.0)
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(pid, signal.SIGKILL)
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        proc.wait(timeout=10.0)
            setattr(self, proc_attr, None)
        lh = getattr(self, log_attr)
        if lh is not None:
            lh.close()
            setattr(self, log_attr, None)

    def stop_all(self) -> None:
        self._stop_proc("adapter_proc", "_ad_log")
        self._stop_proc("gateway_proc", "_gw_log")

    def headers(self, *, user: str = LOCAL_USER_ID, channel: str = LOCAL_CHANNEL, conv_id: str | None = None) -> dict[str, str]:
        hdrs = authenticated_headers(self.agent_home, user=user, channel=channel)
        hdrs["Content-Type"] = "application/json"
        if conv_id:
            hdrs["X-Conversation-Id"] = conv_id
        return hdrs

    def post_json(
        self,
        path: str,
        body: dict[str, Any],
        *,
        user: str = LOCAL_USER_ID,
        channel: str = LOCAL_CHANNEL,
        conv_id: str | None = None,
        timeout: float = 30.0,
    ) -> tuple[int, dict[str, Any]]:
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers=self.headers(user=user, channel=channel, conv_id=conv_id),
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                return exc.code, json.loads(raw)
            except ValueError:
                return exc.code, {"raw": raw}

    def get_json(
        self,
        path: str,
        *,
        user: str = LOCAL_USER_ID,
        channel: str = LOCAL_CHANNEL,
        conv_id: str | None = None,
        timeout: float = 30.0,
    ) -> tuple[int, dict[str, Any]]:
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            headers=self.headers(user=user, channel=channel, conv_id=conv_id),
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                return exc.code, json.loads(raw)
            except ValueError:
                return exc.code, {"raw": raw}

    def terminal_control(self, command: str, *, conv_id: str = "conv-term") -> tuple[int, dict[str, Any]]:
        msg_id = f"ctrl-{uuid.uuid4().hex[:8]}"
        st, body = 500, {}
        for attempt in range(8):
            st, body = self.post_json(
                "/control",
                {
                    "command": command,
                    "user_id": LOCAL_USER_ID,
                    "channel": LOCAL_CHANNEL,
                    "conversation_id": conv_id,
                    "metadata": {"message_id": msg_id},
                },
                conv_id=conv_id,
            )
            details = body.get("details") if isinstance(body, dict) else None
            if (
                isinstance(details, dict)
                and details.get("retryable") is True
                and details.get("effect_outcome") == "not_started"
                and attempt < 7
            ):
                time.sleep(0.15)
                continue
            return st, body
        return st, body

    def terminal_ask_async(self, goal: str, *, conv_id: str = "conv-term") -> tuple[int, dict[str, Any]]:
        return self.post_json(
            "/ask",
            {
                "goal": goal,
                "user_id": LOCAL_USER_ID,
                "channel": LOCAL_CHANNEL,
                "conversation_id": conv_id,
                "metadata": {"message_id": f"ask-{uuid.uuid4().hex[:8]}"},
            },
            conv_id=conv_id,
        )

    def terminal_wait_result(self, request_id: str, *, timeout: float = 30.0) -> dict[str, Any]:
        non_terminal = {"processing", "queued", "pending", "running", "accepted"}
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            st, data = self.get_json(f"/result/{urllib.parse.quote(request_id, safe='')}")
            if st == 200 and str(data.get("status") or "").lower() not in non_terminal:
                return data
            time.sleep(0.04)
        raise AssertionError(f"timeout waiting /result/{request_id}")

    def terminal_ask(self, goal: str, *, conv_id: str = "conv-term", timeout: float = 30.0) -> dict[str, Any]:
        st, body = self.terminal_ask_async(goal, conv_id=conv_id)
        assert st in (200, 202), f"ask failed: {st} {body}"
        rid = str(body.get("request_id") or "")
        assert rid, f"no request_id: {body}"
        return self.terminal_wait_result(rid, timeout=timeout)

    def run_plain_cli_session(self, lines: list[str], *, session_id: str = "conv-plain", timeout: float = 45.0) -> tuple[int, str]:
        """运行真实的 `agent_py_agent chat --plain --gateway` 终端客户端子进程。"""
        env = self._base_env()
        proc = subprocess.run(
            self._python_cmd("--plain", "chat", "--gateway"),
            cwd=self.workspace_dir,
            env=env,
            input="\n".join(lines) + "\n",
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, (proc.stdout or "") + "\n" + (proc.stderr or "")

    def feishu_send(
        self,
        text: str,
        *,
        user_id: str = ADMIN_FEISHU_ID,
        chat_id: str = ADMIN_CHAT_ID,
        chat_type: str = "p2p",
        mention_bot: bool = False,
        timeout: float = 25.0,
    ) -> str:
        since = self.fake_feishu.event_count()
        self.event_seq += 1
        seq = self.event_seq
        mid = f"om_g209_{seq:04d}"
        eid = f"ev_g209_{seq:04d}"
        mentions: list[dict[str, Any]] = []
        final_text = text
        if mention_bot:
            final_text = f"@_user_1 {text}".strip()
            mentions.append({"key": "@_user_1", "id": {"open_id": BOT_OPEN_ID}, "name": "G209Bot"})
        msg_obj: dict[str, Any] = {
            "message_id": mid,
            "chat_id": chat_id,
            "chat_type": chat_type,
            "message_type": "text",
            "content": json.dumps({"text": final_text}, ensure_ascii=False),
            "create_time": str(int(time.time() * 1000)),
        }
        if mentions:
            msg_obj["mentions"] = mentions
        payload = {
            "schema": "2.0",
            "header": {
                "event_id": eid,
                "event_type": "im.message.receive_v1",
                "create_time": str(int(time.time() * 1000)),
                "app_id": FEISHU_APP_ID,
            },
            "event": {
                "sender": {"sender_id": {"open_id": user_id}, "sender_type": "user"},
                "message": msg_obj,
            },
        }
        target = self.inbox_dir / f"{seq:04d}_{eid}.json"
        tmp = target.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(target)
        ev = self.fake_feishu.wait_for_reply(mid, since_seq=since, timeout=timeout)
        return str(ev.get("text") or "")

    def collect_log_errors(self) -> list[str]:
        errors: list[str] = []
        for log_file in sorted(self.root.glob("*.log")):
            text = log_file.read_text(encoding="utf-8", errors="replace")
            for line in text.splitlines():
                if " ERROR " in line or "Traceback (most recent call last)" in line:
                    errors.append(f"{log_file.name}: {line[:200]}")
        return errors


_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_ISO_TS_RE = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?")
_SHORT_TS_RE = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}")
_ID_RE = re.compile(r"\b(?:req|thread|msg|evt|turn|run|task|srun|job|op|ctrl|ask|guid|wake|cand|mem|sess|om|ev)[_-][A-Za-z0-9_-]{4,}\b")
_DUR_RE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:ms|s|秒|分钟)\b")
_PORT_RE = re.compile(r"127\.0\.0\.1:\d+")


def normalize_reply(text: str, *, root: Path | None = None) -> str:
    s = str(text or "").strip()
    if root is not None:
        s = s.replace(str(root), "<ROOT>")
        s = s.replace(str(root.resolve()), "<ROOT>")
    s = _PORT_RE.sub("127.0.0.1:<PORT>", s)
    s = _UUID_RE.sub("<UUID>", s)
    s = _ISO_TS_RE.sub("<TS>", s)
    s = _SHORT_TS_RE.sub("<TS>", s)
    s = _ID_RE.sub("<ID>", s)
    s = _DUR_RE.sub("<DUR>", s)
    return " ".join(s.split())
