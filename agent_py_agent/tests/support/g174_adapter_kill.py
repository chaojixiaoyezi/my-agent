"""G174 飞书适配器进程突然断电演练（真实 Gateway + 真实 Adapter 双子进程 + SIGKILL）共享夹具与核对器。

只服务 test_fc_g174_*.py，不修改产品代码，不切回旧文件布局，不改产品默认租约时长。
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import agent_py_agent
from agent_py_agent.agent.adapter.protocol import provider_message_reference
from agent_py_agent.agent.gateway_parts.input_delivery_service import read_gateway_input_receipt
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.request_audit_records import (
    OutcomeQuery,
    request_outcome_records,
)
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.agent.user_space.runtime_paths import runtime_paths_for_agent
from agent_py_agent.tests.support.ci_authenticated_gateway import authenticated_headers

FEISHU_USER_ID = "ou_g174_user1"
FEISHU_CHAT_ID = "oc_g174_chat1"
RECOVERY_TIMEOUT_SECONDS = 60.0


@dataclass(frozen=True)
class FedMessage:
    seq: int
    message_id: str
    token: str
    content: str
    user_id: str = FEISHU_USER_ID
    conversation_id: str = FEISHU_CHAT_ID


def _extract_token(text: str) -> str:
    for part in text.split():
        if part.startswith("TOK_"):
            return part.strip(".,;:!?[]()")
    return ""


class G174MockLLMServer:
    """本地回环 OpenAI 兼容假模型：支持慢速思考（SLOW_3S）和进入观测。"""

    def __init__(self, *, slow_seconds: float = 3.0) -> None:
        self.slow_seconds = slow_seconds
        self._lock = threading.Lock()
        self.calls: list[dict[str, Any]] = []
        self._any_entered = threading.Condition(self._lock)
        self._stop_event = threading.Event()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def api_base(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{self._server.server_port}/v1"

    def wait_for_prompt_entered(self, token: str, *, timeout: float = 30.0) -> None:
        deadline = time.monotonic() + timeout
        with self._lock:
            while time.monotonic() < deadline:
                if any(token in item["prompt"] for item in self.calls):
                    return
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    self._any_entered.wait(timeout=min(0.1, remaining))
        raise AssertionError(f"等待 {timeout}s 后假模型未收到包含 {token!r} 的请求")

    def start(self) -> None:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                payload = json.loads(raw.decode("utf-8"))
                messages = payload.get("messages") or []
                user_texts = [
                    str(m.get("content") or "")
                    for m in messages
                    if isinstance(m, dict) and m.get("role") == "user"
                ]
                last_user = ""
                for text in reversed(user_texts):
                    if _extract_token(text):
                        last_user = text
                        break
                if not last_user and user_texts:
                    last_user = user_texts[-1]
                is_slow = "SLOW_3S" in last_user
                tag = _extract_token(last_user)
                with outer._lock:
                    outer.calls.append({"prompt": last_user, "tag": tag, "slow": is_slow, "at": time.monotonic()})
                    outer._any_entered.notify_all()
                if is_slow:
                    outer._stop_event.wait(timeout=outer.slow_seconds)
                reply = f"G174_REPLY[{tag}]" if tag else f"G174_REPLY[{last_user[:32]}]"
                if payload.get("stream"):
                    chunks = [
                        {
                            "id": f"g174-{tag or 'msg'}",
                            "object": "chat.completion.chunk",
                            "choices": [
                                {"index": 0, "delta": {"role": "assistant", "content": reply}, "finish_reason": None}
                            ],
                        },
                        {
                            "id": f"g174-{tag or 'msg'}",
                            "object": "chat.completion.chunk",
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                        },
                    ]
                    body = (
                        "".join(f"data: {json.dumps(c, ensure_ascii=False)}\n\n" for c in chunks)
                        + "data: [DONE]\n\n"
                    ).encode("utf-8")
                    mime = "text/event-stream"
                else:
                    body = json.dumps(
                        {
                            "id": f"g174-{tag or 'msg'}",
                            "object": "chat.completion",
                            "choices": [
                                {
                                    "index": 0,
                                    "message": {"role": "assistant", "content": reply},
                                    "finish_reason": "stop",
                                }
                            ],
                            "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
                        },
                        ensure_ascii=False,
                    ).encode("utf-8")
                    mime = "application/json"
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                    self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop_event.set()
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None


_ADAPTER_SITECUSTOMIZE_TEMPLATE = r'''
import json
import os
import threading
import time
from pathlib import Path

_FAKE_DIR = os.environ.get("G174_FAKE_FEISHU_DIR", "").strip()
_HOOK_MODE = os.environ.get("G174_HOOK_MODE", "").strip()
_HOOK_MARKER = os.environ.get("G174_HOOK_MARKER", "").strip()
_HOOK_READY = os.environ.get("G174_HOOK_READY_FILE", "").strip()
_ADAPTER_READY = os.environ.get("G174_ADAPTER_READY_FILE", "").strip()


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def _signal_and_pause() -> None:
    if _HOOK_READY:
        _atomic_write_text(Path(_HOOK_READY), str(os.getpid()))
    time.sleep(180.0)


if _FAKE_DIR:
    from agent_py_agent.agent.adapter.base import BaseChannelAdapter
    from agent_py_agent.agent.adapter.protocol import IncomingMessage, OutgoingMessage
    from agent_py_agent.cli import adapter as cli_adapter_mod

    class LocalFakeFeishuAdapter(BaseChannelAdapter):
        adapter_name = "feishu"
        provider_idempotent_delivery = True
        provider_delivery_queryable = False
        provider_idempotency_window_seconds = 86400.0
        supports_edit_progress = False
        supports_progress_cards = False
        supports_component_receipts = False

        def __init__(self, config: dict, fake_dir: Path) -> None:
            super().__init__(config)
            self._fake_dir = fake_dir
            self._inbox = fake_dir / "inbox"
            self._dispatched = fake_dir / "dispatched"
            self._outbox = fake_dir / "outbox.jsonl"
            self._inbox.mkdir(parents=True, exist_ok=True)
            self._dispatched.mkdir(parents=True, exist_ok=True)
            self._session_lock_enabled = False
            self._stop_ev = threading.Event()
            self._thread: threading.Thread | None = None
            self._write_lock = threading.Lock()

        def start(self) -> None:
            self._running = True
            self._stop_ev.clear()
            self._thread = threading.Thread(target=self._poll_inbox, name="g174-fake-feishu", daemon=True)
            self._thread.start()
            if _ADAPTER_READY:
                _atomic_write_text(Path(_ADAPTER_READY), str(os.getpid()))

        def stop(self) -> None:
            self._running = False
            self._stop_ev.set()
            if self._thread is not None and self._thread.is_alive():
                self._thread.join(timeout=3.0)

        def _poll_inbox(self) -> None:
            while not self._stop_ev.is_set():
                try:
                    files = sorted(
                        p for p in self._inbox.iterdir()
                        if p.is_file() and p.suffix == ".json" and not p.name.startswith(".")
                    )
                except OSError:
                    files = []
                for path in files:
                    if self._stop_ev.is_set():
                        return
                    try:
                        data = json.loads(path.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        continue
                    msg = IncomingMessage(
                        channel="feishu",
                        user_id=str(data["user_id"]),
                        content=str(data["content"]),
                        message_id=str(data["message_id"]),
                        conversation_id=str(data["conversation_id"]),
                        timestamp=float(data.get("timestamp") or time.time()),
                        metadata=dict(data.get("metadata") or {}),
                    )
                    res = self._dispatch(msg)
                    if res is not False:
                        dest = self._dispatched / path.name
                        try:
                            path.replace(dest)
                        except OSError:
                            pass
                self._stop_ev.wait(0.02)

        def send_message(self, user_id: str, message: OutgoingMessage) -> bool:
            meta = dict(getattr(message, "metadata", None) or {})
            entry = {
                "user_id": str(user_id),
                "content": str(message.content or ""),
                "dedupe_key": str(meta.get("delivery_idempotency_key") or ""),
                "gateway_request_id": str(meta.get("gateway_request_id") or ""),
                "reply_to": str(meta.get("reply_to") or ""),
                "conversation_id": str(meta.get("conversation_id") or ""),
                "pid": os.getpid(),
                "at": time.time(),
            }
            line = json.dumps(entry, ensure_ascii=False) + "\n"
            with self._write_lock:
                with self._outbox.open("a", encoding="utf-8") as fh:
                    fh.write(line)
                    fh.flush()
                    os.fsync(fh.fileno())
            return True

        def send_progress_placeholder(self, user_id: str, message_id: str = "") -> str:
            return f"ph-{message_id}" if message_id else "ph-default"

        def clear_progress_placeholder(self, user_id: str, handle: str) -> None:
            return None

        def runtime_status(self) -> dict:
            return {"running": self._running, "connected": self._running}

    _orig_register = cli_adapter_mod._register_channel_adapter

    def _patched_register(manager, channel: str, agent) -> None:
        if channel == "feishu":
            fake_adapter = LocalFakeFeishuAdapter(
                config=cli_adapter_mod._feishu_adapter_config(agent),
                fake_dir=Path(_FAKE_DIR),
            )
            fake_adapter.on_message(lambda msg: manager.route_message(msg))
            manager.register_adapter(fake_adapter)
            return
        _orig_register(manager, channel, agent)

    cli_adapter_mod._register_channel_adapter = _patched_register

if _HOOK_MODE and _HOOK_MARKER:
    if _HOOK_MODE == "after_put_before_claim":
        from agent_py_agent.agent.adapter.ingress import GatewayIngressStore

        _orig_claim = GatewayIngressStore.claim

        def _hook_claim(self, observed, *, owner, now, ttl):
            if observed.state == "prepared" and _HOOK_MARKER in str(observed.content or ""):
                _signal_and_pause()
            return _orig_claim(self, observed, owner=owner, now=now, ttl=ttl)

        GatewayIngressStore.claim = _hook_claim

    elif _HOOK_MODE == "after_claim_before_submit":
        from agent_py_agent.agent.adapter.ingress import GatewayAdapterDeliveryWorker

        _orig_next = GatewayAdapterDeliveryWorker._next_record

        def _hook_next_before_submit(self, record):
            if record.state == "payload_ready" and _HOOK_MARKER in str(record.content or ""):
                _signal_and_pause()
            return _orig_next(self, record)

        GatewayAdapterDeliveryWorker._next_record = _hook_next_before_submit

    elif _HOOK_MODE == "after_submit_before_record":
        from agent_py_agent.agent.adapter.ingress import GatewayAdapterDeliveryWorker

        _orig_next = GatewayAdapterDeliveryWorker._next_record

        def _hook_next_after_submit(self, record):
            res = _orig_next(self, record)
            if record.state == "payload_ready" and _HOOK_MARKER in str(record.content or ""):
                _signal_and_pause()
            return res

        GatewayAdapterDeliveryWorker._next_record = _hook_next_after_submit

    elif _HOOK_MODE == "after_gateway_done_before_send":
        from agent_py_agent.agent.adapter.delivery import GatewayReplyDeliveryWorker

        _orig_deliver_final = GatewayReplyDeliveryWorker._deliver_final

        def _hook_deliver_final(self, record, text):
            if _HOOK_MARKER in str(text or ""):
                _signal_and_pause()
            return _orig_deliver_final(self, record, text)

        GatewayReplyDeliveryWorker._deliver_final = _hook_deliver_final

    elif _HOOK_MODE == "after_send_before_mark_sent":
        from agent_py_agent.agent.adapter.delivery import GatewayReplyDeliveryWorker

        _orig_record_sent = GatewayReplyDeliveryWorker._record_sent

        def _hook_record_sent(self, record):
            matched = False
            if _FAKE_DIR:
                outbox = Path(_FAKE_DIR) / "outbox.jsonl"
                if outbox.is_file():
                    for line in outbox.read_text(encoding="utf-8", errors="replace").splitlines():
                        try:
                            item = json.loads(line)
                        except ValueError:
                            continue
                        if item.get("gateway_request_id") == record.request_id and _HOOK_MARKER in str(
                            item.get("content") or ""
                        ):
                            matched = True
                            break
            if matched:
                _signal_and_pause()
            return _orig_record_sent(self, record)

        GatewayReplyDeliveryWorker._record_sent = _hook_record_sent
'''


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_until(predicate, *, timeout: float = 60.0, interval: float = 0.05, desc: str = "condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        val = predicate()
        if val:
            return val
        time.sleep(interval)
    raise AssertionError(f"等待 {timeout}s 后未满足条件：{desc}")


def wait_for_file(path: Path, *, timeout: float = 30.0) -> None:
    wait_until(lambda: path.is_file() and path.stat().st_size > 0, timeout=timeout, interval=0.02, desc=str(path))


@dataclass
class G174AdapterKillHarness:
    tmp_path: Path
    scenario: str
    mock_llm: G174MockLLMServer
    port: int = field(default_factory=_free_port)
    gateway_proc: subprocess.Popen | None = None
    adapter_proc: subprocess.Popen | None = None
    _gw_log: Any = None
    _ad_log: Any = None
    gw_run_index: int = 0
    ad_run_index: int = 0
    msg_seq: int = 0
    fed_messages: list[FedMessage] = field(default_factory=list)

    @property
    def agent_home(self) -> Path:
        return self.tmp_path / "owners" / "local" / "g174_home"

    @property
    def home_dir(self) -> Path:
        return self.tmp_path / "proc_home"

    @property
    def workspace_dir(self) -> Path:
        return self.tmp_path / "workspace"

    @property
    def fake_feishu_dir(self) -> Path:
        return self.tmp_path / "fake_feishu"

    @property
    def outbox_path(self) -> Path:
        return self.fake_feishu_dir / "outbox.jsonl"

    @property
    def config_path(self) -> Path:
        return self.tmp_path / "agent.yaml"

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def prepare_config(self) -> None:
        self.agent_home.mkdir(parents=True, exist_ok=True)
        self.home_dir.mkdir(parents=True, exist_ok=True)
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        (self.fake_feishu_dir / "inbox").mkdir(parents=True, exist_ok=True)
        (self.fake_feishu_dir / "dispatched").mkdir(parents=True, exist_ok=True)
        self.config_path.write_text(
            "\n".join(
                [
                    f"gateway_port: {self.port}",
                    "gateway_bind_host: 127.0.0.1",
                    f"my_agent_home: {self.agent_home}",
                    "model_backend: openai_compatible",
                    "model_name: g174-mock-model",
                    f"api_base: {self.mock_llm.api_base}",
                    "api_key: g174-test-key",
                    "model_context_window_tokens: 96000",
                    "enable_self_learning: false",
                    "enable_plugins: false",
                    "business_spaces_enabled: false",
                    "enable_tools: false",
                    "enable_decision_model: false",
                    "home_context_enabled: false",
                    "memory_curator_enabled: false",
                    "gateway_per_user_owner_scoping: true",
                    "gateway_user_inflight_limit: 2",
                    "gateway_max_workers: 4",
                    "feishu_session_lock_enabled: false",
                ]
            )
            + "\n",
            encoding="utf-8",
        )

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
        env["HOME"] = str(self.home_dir)
        env["MY_AGENT_HOME"] = str(self.agent_home)
        env["MY_AGENT_CONFIG"] = str(self.config_path)
        env["XDG_CONFIG_HOME"] = str(self.home_dir / ".config")
        env["XDG_CACHE_HOME"] = str(self.home_dir / ".cache")
        env["XDG_STATE_HOME"] = str(self.home_dir / ".state")
        env["TMPDIR"] = str(self.tmp_path)
        env["PYTHONNOUSERSITE"] = "1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env.pop("MY_AGENT_HOSTING_GATEWAY_PID", None)
        return env

    def _python_cmd(self, *args: str) -> list[str]:
        gil = ("-X", "gil=0") if getattr(sys, "_is_gil_enabled", lambda: True)() is False else ()
        return [sys.executable, *gil, "-m", "agent_py_agent", "--config", str(self.config_path), *args]

    def start_gateway(self) -> None:
        self.prepare_config()
        self.gw_run_index += 1
        env = self._base_env()
        log_path = self.tmp_path / f"gateway_run_{self.gw_run_index}.log"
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
            self._configure_feishu_user_model()

    def _wait_gateway_ready(self, *, timeout: float = 45.0) -> None:
        assert self.gateway_proc is not None
        pid = self.gateway_proc.pid

        def _check():
            assert self.gateway_proc is not None
            if self.gateway_proc.poll() is not None:
                log_path = self.tmp_path / f"gateway_run_{self.gw_run_index}.log"
                tail = log_path.read_text(encoding="utf-8", errors="replace")[-3000:] if log_path.exists() else ""
                raise AssertionError(f"Gateway 提前退出 (code={self.gateway_proc.returncode})\n{tail}")
            try:
                with urllib.request.urlopen(f"{self.base_url}/status", timeout=1.0) as resp:
                    if resp.status != 200:
                        return None
                    data = json.loads(resp.read().decode("utf-8"))
                    if data.get("status") == "running" and data.get("pid") == pid:
                        return data
            except OSError:
                return None
            return None

        wait_until(_check, timeout=timeout, interval=0.05, desc=f"gateway pid={pid} /status running")

    def _configure_feishu_user_model(self) -> None:
        profile_id = str(uuid.uuid4())
        headers = authenticated_headers(self.agent_home, user=FEISHU_USER_ID, channel="feishu")
        headers["Content-Type"] = "application/json"

        def _post(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            req = urllib.request.Request(
                f"{self.base_url}/client/models",
                data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=10.0) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                raw = exc.read().decode("utf-8", errors="replace")
                return exc.code, {"raw": raw}

        st1, b1 = _post(
            {
                "operation": "add",
                "conversation_id": FEISHU_CHAT_ID,
                "profile_id": profile_id,
                "profile": {
                    "model_backend": "openai_compatible",
                    "model_name": "g174-mock-model",
                    "api_base": self.mock_llm.api_base,
                    "api_key": "g174-test-key",
                    "model_context_window_tokens": 96000,
                },
            }
        )
        assert st1 == 200 and b1.get("ok") is True, f"添加模型配置失败: {st1} {b1}"
        st2, b2 = _post(
            {
                "operation": "select",
                "conversation_id": FEISHU_CHAT_ID,
                "profile_id": profile_id,
            }
        )
        assert st2 == 200 and b2.get("ok") is True, f"选择模型配置失败: {st2} {b2}"

    def start_adapter(
        self,
        *,
        hook_mode: str = "",
        hook_marker: str = "",
        hook_ready_file: Path | None = None,
    ) -> None:
        self.prepare_config()
        self.ad_run_index += 1
        hook_dir = self.tmp_path / f"_adapter_site_{self.ad_run_index}"
        hook_dir.mkdir(parents=True, exist_ok=True)
        (hook_dir / "sitecustomize.py").write_text(_ADAPTER_SITECUSTOMIZE_TEMPLATE, encoding="utf-8")

        ready_file = self.tmp_path / f"adapter_ready_{self.ad_run_index}.pid"
        ready_file.unlink(missing_ok=True)

        env = self._base_env(extra_py_paths=[str(hook_dir)])
        env["G174_FAKE_FEISHU_DIR"] = str(self.fake_feishu_dir)
        env["G174_ADAPTER_READY_FILE"] = str(ready_file)
        if hook_mode:
            env["G174_HOOK_MODE"] = hook_mode
            env["G174_HOOK_MARKER"] = hook_marker
            if hook_ready_file is not None:
                env["G174_HOOK_READY_FILE"] = str(hook_ready_file)

        log_path = self.tmp_path / f"adapter_run_{self.ad_run_index}.log"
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

        def _ready():
            assert self.adapter_proc is not None
            if self.adapter_proc.poll() is not None:
                tail = log_path.read_text(encoding="utf-8", errors="replace")[-3000:] if log_path.exists() else ""
                raise AssertionError(f"Adapter 提前退出 (code={self.adapter_proc.returncode})\n{tail}")
            return ready_file.is_file() and ready_file.stat().st_size > 0

        wait_until(_ready, timeout=30.0, interval=0.05, desc=f"adapter run {self.ad_run_index} ready")

    def kill_9_adapter(self) -> None:
        assert self.adapter_proc is not None
        pid = self.adapter_proc.pid
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)
        self.adapter_proc.wait(timeout=10)
        with contextlib.suppress(ProcessLookupError):
            os.killpg(pid, signal.SIGKILL)
        self.adapter_proc = None
        if self._ad_log is not None:
            self._ad_log.close()
            self._ad_log = None

    def kill_9_gateway(self) -> None:
        assert self.gateway_proc is not None
        pid = self.gateway_proc.pid
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)
        self.gateway_proc.wait(timeout=10)
        with contextlib.suppress(ProcessLookupError):
            os.killpg(pid, signal.SIGKILL)
        self.gateway_proc = None
        if self._gw_log is not None:
            self._gw_log.close()
            self._gw_log = None

    def kill_9_both(self) -> None:
        assert self.adapter_proc is not None and self.gateway_proc is not None
        ad_pid = self.adapter_proc.pid
        gw_pid = self.gateway_proc.pid
        with contextlib.suppress(ProcessLookupError):
            os.kill(ad_pid, signal.SIGKILL)
        with contextlib.suppress(ProcessLookupError):
            os.kill(gw_pid, signal.SIGKILL)
        self.adapter_proc.wait(timeout=10)
        self.gateway_proc.wait(timeout=10)
        with contextlib.suppress(ProcessLookupError):
            os.killpg(ad_pid, signal.SIGKILL)
        with contextlib.suppress(ProcessLookupError):
            os.killpg(gw_pid, signal.SIGKILL)
        self.adapter_proc = None
        self.gateway_proc = None
        if self._ad_log is not None:
            self._ad_log.close()
            self._ad_log = None
        if self._gw_log is not None:
            self._gw_log.close()
            self._gw_log = None

    def stop_all_gracefully(self) -> None:
        for proc_attr, log_attr in (("adapter_proc", "_ad_log"), ("gateway_proc", "_gw_log")):
            proc = getattr(self, proc_attr)
            if proc is not None:
                pid = proc.pid
                if proc.poll() is None:
                    with contextlib.suppress(ProcessLookupError):
                        proc.send_signal(signal.SIGTERM)
                    try:
                        proc.wait(timeout=8)
                    except subprocess.TimeoutExpired:
                        with contextlib.suppress(ProcessLookupError):
                            os.killpg(pid, signal.SIGKILL)
                        proc.wait(timeout=5)
                setattr(self, proc_attr, None)
            log_handle = getattr(self, log_attr)
            if log_handle is not None:
                log_handle.close()
                setattr(self, log_attr, None)

    def feed_message(self, content: str, token: str) -> FedMessage:
        self.msg_seq += 1
        seq = self.msg_seq
        message_id = f"om_{self.scenario}_{seq:03d}_{uuid.uuid4().hex[:8]}"
        msg = FedMessage(seq=seq, message_id=message_id, token=token, content=content)
        self.fed_messages.append(msg)
        payload = {
            "user_id": msg.user_id,
            "conversation_id": msg.conversation_id,
            "message_id": msg.message_id,
            "content": msg.content,
            "timestamp": time.time(),
            "metadata": {
                "feishu_chat_type": "p2p",
                "feishu_chat_id": msg.conversation_id,
            },
        }
        target = self.fake_feishu_dir / "inbox" / f"{seq:04d}_{message_id}.json"
        tmp = target.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(target)
        return msg

    def wait_dispatched(self, msg: FedMessage, *, timeout: float = 15.0) -> None:
        dispatched_file = self.fake_feishu_dir / "dispatched" / f"{msg.seq:04d}_{msg.message_id}.json"
        wait_until(lambda: dispatched_file.is_file(), timeout=timeout, interval=0.02, desc=f"dispatched {msg.message_id}")

    def read_outbox(self) -> list[dict[str, Any]]:
        if not self.outbox_path.is_file():
            return []
        rows: list[dict[str, Any]] = []
        for line in self.outbox_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            with contextlib.suppress(ValueError):
                item = json.loads(line)
                if isinstance(item, dict):
                    rows.append(item)
        return rows

    def _own_reply(self, msg: FedMessage) -> dict[str, Any] | None:
        return next((row for row in self.read_outbox() if row.get("reply_to") == msg.message_id), None)

    def wait_outbox_for_message(self, msg: FedMessage, *, timeout: float = RECOVERY_TIMEOUT_SECONDS) -> dict[str, Any]:
        return wait_until(lambda: self._own_reply(msg), timeout=timeout, interval=0.05,
                          desc=f"outbox reply for {msg.message_id} ({msg.token})")

    def _gateway_root(self) -> Path:
        main_home = home_paths(self.agent_home)
        main_owner_home = resolve_owner_home(self.agent_home, OwnerIdentity.local_main())
        return runtime_paths_for_agent(None, main_owner_home.home_dir, main_home)["gateway_workspace"]

    def _gateway_state_db_path(self) -> Path:
        return self._gateway_root() / "gateway_state.sqlite3"

    def _request_ids(self, msg: FedMessage) -> list[str]:
        """这条消息在网关里登记成了哪些请求。"""
        conn = sqlite3.connect(f"file:{self._gateway_state_db_path()}?mode=ro", uri=True, timeout=10.0)
        try:
            rows = conn.execute("SELECT request_id FROM gw_ingress_correlation WHERE message_ref=?",
                                (provider_message_reference(msg.message_id),)).fetchall()
        finally:
            conn.close()
        return sorted({str(row[0] or "").strip() for row in rows} - {""})

    def _joined_turn(self, msg: FedMessage) -> str:
        """前一条还在答时到的消息会并进那一轮一起答；返回并进了哪一轮，单独成一轮的返回空。"""
        for request_id in self._request_ids(msg):
            receipt = read_gateway_input_receipt(gateway_paths_from_root(self._gateway_root()), request_id)
            if receipt is not None and receipt.state == "consumed":
                return receipt.target_turn_id
        return ""

    def _answered_with_another(self, msg: FedMessage) -> bool:
        turn = self._joined_turn(msg)
        seen_by_model = any(msg.token in call["prompt"] for call in self.mock_llm.calls)
        return bool(turn) and seen_by_model and any(row.get("gateway_request_id") == turn for row in self.read_outbox())

    def _snapshot_adapter_tables(self) -> dict[str, Any]:
        db_path = self._gateway_state_db_path()
        if not db_path.is_file():
            return {"db_exists": False}
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
        try:
            now = time.time()
            snap: dict[str, Any] = {"now": round(now, 2)}
            for table in ("gw_ingress_entries", "gw_ingress_lanes", "gw_ingress_lane_heads", "ch_delivery_pending"):
                exists = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
                ).fetchone()
                if not exists:
                    snap[table] = "missing"
                    continue
                if table == "gw_ingress_entries":
                    rows = conn.execute(
                        "SELECT ingress_id, state, due_at FROM gw_ingress_entries WHERE state != 'completed'"
                    ).fetchall()
                    snap[table] = [(r[0][:12], r[1], round(float(r[2]) - now, 2)) for r in rows]
                elif table == "ch_delivery_pending":
                    rows = conn.execute(
                        "SELECT stable_id, watch_kind, due_at FROM ch_delivery_pending"
                    ).fetchall()
                    snap[table] = [(r[0][:16], r[1], round(float(r[2]) - now, 2)) for r in rows]
                else:
                    snap[table] = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            return snap
        finally:
            conn.close()

    def verify_recovery_and_all_assertions(
        self,
        *,
        restart_started: float,
        allow_same_dedupe_replay_ids: set[str] | None = None,
        require_exact_reply_token: bool = True,
        may_join_a_turn: bool = False,
    ) -> float:
        """核对全部 5 项硬指标，缺一样就红。返回恢复耗时（秒）。"""
        allow_replay = allow_same_dedupe_replay_ids or set()
        pre_restart_messages = list(self.fed_messages)
        joined: set[str] = set()

        # 1. 每条消息在 60 秒内都有回复
        for msg in pre_restart_messages:
            remaining = max(0.5, RECOVERY_TIMEOUT_SECONDS - (time.monotonic() - restart_started))
            try:
                if may_join_a_turn:
                    wait_until(lambda msg=msg: self._own_reply(msg) or self._answered_with_another(msg),
                               timeout=remaining, desc=f"answer for {msg.message_id} ({msg.token})")
                    if self._own_reply(msg) is None:
                        joined.add(msg.message_id)
                else:
                    self.wait_outbox_for_message(msg, timeout=remaining)
            except AssertionError as exc:
                snap = self._snapshot_adapter_tables()
                outbox = self.read_outbox()
                raise AssertionError(
                    f"{exc}；重启后已过 {time.monotonic() - restart_started:.2f}s，"
                    f"adapter 表快照={snap}，outbox 条数={len(outbox)}"
                ) from exc

        recovery_seconds = round(time.monotonic() - restart_started, 2)
        assert recovery_seconds <= RECOVERY_TIMEOUT_SECONDS, (
            f"恢复耗时 {recovery_seconds}s 超过 {RECOVERY_TIMEOUT_SECONDS}s"
        )

        # 4. 重启后立刻再发一条，正常回复
        post_tok = f"TOK_{self.scenario}_POST_RESTART"
        post_msg = self.feed_message(f"重启后立刻发消息 {post_tok}", post_tok)
        post_reply = self.wait_outbox_for_message(post_msg, timeout=30.0)
        assert f"G174_REPLY[{post_tok}]" in str(post_reply.get("content") or ""), (
            f"重启后新消息答复异常: {post_reply}"
        )

        # 等待适配器把最后一条的 sent 回执和 ingress completed 落盘（最多 10 秒）
        def _tables_settled() -> bool:
            snap = self._snapshot_adapter_tables()
            return (
                snap.get("gw_ingress_entries") == []
                and snap.get("gw_ingress_lanes") == 0
                and snap.get("gw_ingress_lane_heads") == 0
                and snap.get("ch_delivery_pending") == []
            )

        try:
            wait_until(_tables_settled, timeout=10.0, interval=0.1, desc="adapter tables settled")
        except AssertionError as exc:
            raise AssertionError(f"适配器表未清空，存在永远停在处理中的记录: {self._snapshot_adapter_tables()}") from exc

        outbox = self.read_outbox()
        all_messages = [msg for msg in self.fed_messages if msg.message_id not in joined]
        joined_tokens: dict[str, list[str]] = {}
        for msg in self.fed_messages:
            if msg.message_id in joined:
                assert len(self._request_ids(msg)) == 1, f"并进别的回合的消息登记了不止一次: {msg}"
                assert not any(row.get("reply_to") == msg.message_id for row in outbox), f"并进去答过又单独答了一次: {msg}"
                joined_tokens.setdefault(self._joined_turn(msg), []).append(msg.token)

        # 2. 回复不重发；第 5 种情况如果再发，必须带同一个去重编号（按编号数 == 1）
        by_reply_to: dict[str, list[dict[str, Any]]] = {}
        for row in outbox:
            rt = str(row.get("reply_to") or "")
            by_reply_to.setdefault(rt, []).append(row)

        for msg in all_messages:
            rows = by_reply_to.get(msg.message_id, [])
            assert rows, f"消息 {msg.message_id} ({msg.token}) 缺少回复"
            dedupe_keys = [str(r.get("dedupe_key") or "").strip() for r in rows]
            assert all(dedupe_keys), f"消息 {msg.message_id} 回复缺少去重编号: {rows}"
            unique_keys = set(dedupe_keys)
            assert len(unique_keys) == 1, f"消息 {msg.message_id} 出现多个不同去重编号: {rows}"
            if msg.message_id not in allow_replay:
                assert len(rows) == 1, f"消息 {msg.message_id} 被重发 {len(rows)} 次: {rows}"
            if require_exact_reply_token or msg.message_id == post_msg.message_id:
                tokens = [msg.token, *joined_tokens.get(str(rows[0].get("gateway_request_id") or ""), [])]
                assert all(any(f"G174_REPLY[{token}]" in str(r.get("content") or "") for token in tokens) for r in rows), (
                    f"消息 {msg.message_id} 回复正文不匹配 {tokens}: {rows}"
                )
            else:
                assert all(str(r.get("content") or "").strip() for r in rows), (
                    f"消息 {msg.message_id} 回复正文为空: {rows}"
                )

        # 3. 同一个人的几条消息按先后顺序答（按去重编号首次出现顺序）
        seen_keys: set[str] = set()
        ordered_reply_tos: list[str] = []
        for row in outbox:
            dk = str(row.get("dedupe_key") or "")
            if dk in seen_keys:
                continue
            seen_keys.add(dk)
            rt = str(row.get("reply_to") or "")
            if rt:
                ordered_reply_tos.append(rt)
        expected_order = [m.message_id for m in all_messages]
        assert ordered_reply_tos == expected_order, (
            f"同一用户回复顺序错乱: expected={expected_order}, observed={ordered_reply_tos}"
        )

        # 1b. 每条消息在网关里正好有一个请求
        self._verify_single_gateway_request_per_message(all_messages, by_reply_to)

        # 5. 所有 SQLite 数据库 PRAGMA integrity_check == ok；适配器表无残留
        self._verify_all_sqlite_integrity()
        final_snap = self._snapshot_adapter_tables()
        assert final_snap.get("gw_ingress_entries") == [], f"gw_ingress_entries 有未完成项: {final_snap}"
        assert final_snap.get("gw_ingress_lanes") == 0, f"gw_ingress_lanes 有残留: {final_snap}"
        assert final_snap.get("gw_ingress_lane_heads") == 0, f"gw_ingress_lane_heads 有残留: {final_snap}"
        assert final_snap.get("ch_delivery_pending") == [], f"ch_delivery_pending 有残留: {final_snap}"

        return recovery_seconds

    def _verify_single_gateway_request_per_message(
        self,
        all_messages: list[FedMessage],
        by_reply_to: dict[str, list[dict[str, Any]]],
    ) -> None:
        gw_paths = gateway_paths_from_root(self._gateway_root())
        seen_request_ids: set[str] = set()
        for msg in all_messages:
            req_ids = self._request_ids(msg)
            assert len(req_ids) == 1, (
                f"消息 {msg.message_id} ({msg.token}) 在 gw_ingress_correlation 中请求数 != 1: {req_ids}"
            )
            req_id = req_ids[0]
            assert req_id not in seen_request_ids, f"不同消息复用了同一个 request_id={req_id}"
            seen_request_ids.add(req_id)

            outbox_req_ids = {str(r.get("gateway_request_id") or "").strip() for r in by_reply_to[msg.message_id]}
            assert outbox_req_ids == {req_id}, (
                f"outbox 的 gateway_request_id 与 ingress 关联不一致: outbox={outbox_req_ids}, corr={req_id}"
            )

            audit = request_outcome_records(
                gw_paths,
                OutcomeQuery(
                    allowed_owners=None,
                    thread_owners={},
                    thread_id="",
                    since=0.0,
                    limit=10,
                    request_id=req_id,
                ),
            )
            assert len(audit["entries"]) == 1, (
                f"网关审计历史中 request_id={req_id} 条数 != 1: {audit}"
            )

    def _verify_all_sqlite_integrity(self) -> None:
        db_files = sorted(
            p
            for p in self.agent_home.rglob("*")
            if p.is_file() and p.suffix.lower() in {".db", ".sqlite", ".sqlite3"}
        )
        assert db_files, f"{self.agent_home} 下未找到任何 SQLite 数据库文件"
        for db_path in db_files:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10.0)
            try:
                rows = conn.execute("PRAGMA integrity_check").fetchall()
            finally:
                conn.close()
            assert rows == [("ok",)], f"SQLite 完整性校验失败: {db_path} -> {rows}"
