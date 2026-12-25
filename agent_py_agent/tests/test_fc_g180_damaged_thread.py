"""G180：会话快照损坏后飞书用户的可见提示、突围路径与定时监控核对（真实 Gateway 子进程）。

接着 175 的 6a：
- 用真网关子进程（夹具自 g175_damage_running.py 拷入并重命名为 G180*）与真 ChannelManager 走回环 HTTP；
- 兼容当前分支（runtime.db 的 kept_files 会话快照行）与线上基线（8b2cd7dc5 磁盘会话 json 文件）；
- 把用户能走出来的路径（换群聊说话、换别的会话说话并在别的会话发 /new、正常会话上的定时监控按时照跑）
  写成绿的回归测试，同时核对原受损会话再次说话、发 /new、查会话列表及重启后的精确表现。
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

import pytest

import agent_py_agent
from agent_py_agent.agent.adapter.base import BaseChannelAdapter
from agent_py_agent.agent.adapter.manager import ChannelManager
from agent_py_agent.agent.adapter.protocol import IncomingMessage, OutgoingMessage
from agent_py_agent.agent.delivery.registry import ChannelStopResult
from agent_py_agent.agent.gateway_parts.client_credentials import GatewayClientCredentials
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.tests.support.ci_authenticated_gateway import authenticated_headers

pytestmark = pytest.mark.slow  # 真网关，一条四十秒


@dataclass(frozen=True)
class G180User:
    name: str
    user_id: str
    channel: str
    conversation_id: str
    owner: OwnerIdentity


def _extract_token(text: str) -> str:
    for part in text.split():
        if part.startswith("TOK_"):
            return part.strip(".,;:!?[]()")
    return ""


class G180MockLLMServer:
    """本地回环 OpenAI 兼容假模型：快速回显并附带 usage。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.calls: list[dict[str, Any]] = []
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def api_base(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{self._server.server_port}/v1"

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
                tag = _extract_token(last_user)
                with outer._lock:
                    outer.calls.append({"prompt": last_user, "tag": tag, "at": time.monotonic()})
                reply = f"G180_REPLY[{tag}]" if tag else f"G180_REPLY[{last_user[:32]}]"
                if payload.get("stream"):
                    chunks = [
                        {
                            "id": f"g180-{tag or 'msg'}",
                            "object": "chat.completion.chunk",
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {"role": "assistant", "content": reply},
                                    "finish_reason": None,
                                }
                            ],
                        },
                        {
                            "id": f"g180-{tag or 'msg'}",
                            "object": "chat.completion.chunk",
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                            "usage": {
                                "prompt_tokens": 15,
                                "completion_tokens": 9,
                                "total_tokens": 24,
                            },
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
                            "id": f"g180-{tag or 'msg'}",
                            "object": "chat.completion",
                            "choices": [
                                {
                                    "index": 0,
                                    "message": {"role": "assistant", "content": reply},
                                    "finish_reason": "stop",
                                }
                            ],
                            "usage": {
                                "prompt_tokens": 15,
                                "completion_tokens": 9,
                                "total_tokens": 24,
                            },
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
            self._thread.join(timeout=5)
            self._thread = None


class G180FeishuAdapter(BaseChannelAdapter):
    """捕获飞书用户最终收到的出站文本，不访问真实飞书网络。"""

    adapter_name = "feishu"

    def __init__(self) -> None:
        super().__init__({})
        self._lock = threading.Lock()
        self._send_calls: list[tuple[str, OutgoingMessage]] = []
        self._session_lock_enabled = False

    def start(self) -> None:
        self._running = True

    def stop(self) -> ChannelStopResult:
        self._running = False
        return ChannelStopResult("exited", str(getattr(self, "_generation_ref", "") or ""))

    def send_message(self, user_id: str, message: OutgoingMessage) -> bool:
        with self._lock:
            self._send_calls.append((user_id, message))
        return True

    def snapshot_len(self) -> int:
        with self._lock:
            return len(self._send_calls)

    def calls_since(self, index: int) -> list[tuple[str, OutgoingMessage]]:
        with self._lock:
            return list(self._send_calls[index:])


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_until(
    predicate,
    *,
    timeout: float = 45.0,
    interval: float = 0.05,
    desc: str = "condition",
):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        val = predicate()
        if val:
            return val
        time.sleep(interval)
    raise AssertionError(f"等待 {timeout}s 后未满足条件：{desc}")


@dataclass
class G180GatewayHarness:
    agent_home: Path
    ctrl_dir: Path
    code_root: Path
    mock_llm: G180MockLLMServer
    users: tuple[G180User, ...]
    port: int = field(default_factory=_free_port)
    process: subprocess.Popen | None = None
    _log_handle: Any = None
    run_index: int = 0

    @property
    def home_dir(self) -> Path:
        return self.ctrl_dir / "proc_home"

    @property
    def workspace_dir(self) -> Path:
        return self.ctrl_dir / "workspace"

    @property
    def config_path(self) -> Path:
        return self.ctrl_dir / "agent.yaml"

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def current_log_path(self) -> Path:
        return self.ctrl_dir / f"gateway_run_{self.run_index}.log"

    def owner_home_dir(self, user: G180User) -> Path:
        return resolve_owner_home(self.agent_home, user.owner).home_dir

    def subprocess_env(self) -> dict[str, str]:
        env = {
            k: os.environ[k]
            for k in ("PATH", "LANG", "LC_ALL", "PYTHON_GIL", "PYTHONDONTWRITEBYTECODE")
            if k in os.environ
        }
        env["PYTHONPATH"] = str(self.code_root)
        env["HOME"] = str(self.home_dir)
        env["MY_AGENT_HOME"] = str(self.agent_home)
        env["MY_AGENT_CONFIG"] = str(self.config_path)
        env["XDG_CONFIG_HOME"] = str(self.home_dir / ".config")
        env["XDG_CACHE_HOME"] = str(self.home_dir / ".cache")
        env["XDG_STATE_HOME"] = str(self.home_dir / ".state")
        env["TMPDIR"] = str(self.ctrl_dir)
        env["PYTHONNOUSERSITE"] = "1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env.pop("MY_AGENT_HOSTING_GATEWAY_PID", None)
        return env

    def run_helper_json(self, code: str, payload: dict[str, Any]) -> dict[str, Any]:
        gil = ("-X", "gil=0") if getattr(sys, "_is_gil_enabled", lambda: True)() is False else ()
        proc = subprocess.run(
            [sys.executable, *gil, "-c", code],
            input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            cwd=self.workspace_dir,
            env=self.subprocess_env(),
            capture_output=True,
            timeout=25.0,
            check=False,
        )
        assert proc.returncode == 0, (
            f"helper 子进程失败 (rc={proc.returncode}):\n"
            f"stdout={proc.stdout.decode('utf-8', 'replace')}\n"
            f"stderr={proc.stderr.decode('utf-8', 'replace')}"
        )
        return json.loads(proc.stdout.decode("utf-8"))

    def prepare_config(self) -> None:
        self.agent_home.mkdir(parents=True, exist_ok=True)
        self.home_dir.mkdir(parents=True, exist_ok=True)
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        self.config_path.write_text(
            "\n".join(
                [
                    f"gateway_port: {self.port}",
                    "gateway_bind_host: 127.0.0.1",
                    f"my_agent_home: {self.agent_home}",
                    "model_backend: openai_compatible",
                    "model_name: g180-mock-model",
                    f"api_base: {self.mock_llm.api_base}",
                    "api_key: g180-test-key",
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
                ]
            )
            + "\n",
            encoding="utf-8",
        )

    def start(self) -> None:
        self.prepare_config()
        self.run_index += 1
        log_path = self.current_log_path
        self._log_handle = log_path.open("wb")
        gil = ("-X", "gil=0") if getattr(sys, "_is_gil_enabled", lambda: True)() is False else ()
        cmd = [
            sys.executable,
            *gil,
            "-m",
            "agent_py_agent",
            "--config",
            str(self.config_path),
            "gateway",
            "run",
        ]
        self.process = subprocess.Popen(
            cmd,
            cwd=self.workspace_dir,
            env=self.subprocess_env(),
            stdin=subprocess.DEVNULL,
            stdout=self._log_handle,
            stderr=subprocess.STDOUT,
            close_fds=True,
            start_new_session=True,
        )
        self._wait_ready()
        if self.run_index == 1:
            self.configure_shared_initial_model()

    def configure_shared_initial_model(self) -> None:
        """由本机管理员发布共享初始模型，使所有飞书私聊和群聊均默认使用本地假模型。"""
        admin = G180User(
            name="admin",
            user_id="local-agent",
            channel="chat",
            conversation_id="admin-model-init",
            owner=OwnerIdentity.local_main(),
        )
        profile_id = str(uuid.uuid4())
        status_add, body_add = self.http_json(
            "POST",
            "/client/models",
            admin,
            {
                "operation": "add",
                "conversation_id": admin.conversation_id,
                "profile_id": profile_id,
                "profile": {
                    "model_backend": "openai_compatible",
                    "model_name": "g180-mock-model",
                    "api_base": self.mock_llm.api_base,
                    "api_key": "g180-test-key",
                    "model_context_window_tokens": 96000,
                },
            },
            timeout=10.0,
        )
        assert status_add == 200 and body_add.get("ok") is True, (status_add, body_add)
        status_init, body_init = self.http_json(
            "POST",
            "/client/models",
            admin,
            {
                "operation": "set_initial",
                "conversation_id": admin.conversation_id,
                "profile_id": profile_id,
            },
            timeout=10.0,
        )
        assert status_init == 200 and body_init.get("ok") is True, (status_init, body_init)

    def get_status(self, *, timeout: float = 5.0) -> dict[str, Any]:
        with urllib.request.urlopen(f"{self.base_url}/status", timeout=timeout) as resp:
            assert resp.status == 200
            return json.loads(resp.read().decode("utf-8"))

    def _wait_ready(self, *, timeout: float = 45.0) -> None:
        assert self.process is not None
        pid = self.process.pid

        def _check():
            assert self.process is not None
            if self.process.poll() is not None:
                tail = (
                    self.current_log_path.read_text(encoding="utf-8", errors="replace")[-3000:]
                    if self.current_log_path.exists()
                    else ""
                )
                raise AssertionError(
                    f"Gateway 子进程提前退出 (rc={self.process.returncode})"
                    f"\n--- log tail ---\n{tail}"
                )
            try:
                data = self.get_status(timeout=1.0)
                if data.get("status") == "running" and data.get("pid") == pid:
                    return data
            except OSError:
                return None
            return None

        _wait_until(_check, timeout=timeout, interval=0.05, desc=f"gateway pid={pid} running")

    def stop_gracefully(self) -> None:
        if self.process is not None:
            pid = self.process.pid
            if self.process.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    self.process.send_signal(signal.SIGTERM)
                try:
                    self.process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(pid, signal.SIGKILL)
                    self.process.wait(timeout=5)
            self.process = None
        if self._log_handle is not None:
            self._log_handle.close()
            self._log_handle = None

    def _headers(self, user: G180User) -> dict[str, str]:
        headers = authenticated_headers(self.agent_home, user=user.user_id, channel=user.channel)
        headers["Content-Type"] = "application/json"
        return headers

    def http_json(
        self,
        method: str,
        path: str,
        user: G180User,
        body: dict[str, Any] | None = None,
        *,
        timeout: float = 15.0,
    ) -> tuple[int, dict[str, Any]]:
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}{path}", data=data, headers=self._headers(user), method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace") if exc.fp is not None else ""
            try:
                parsed = json.loads(raw) if raw else {}
            except ValueError:
                parsed = {"raw": raw}
            return exc.code, parsed

    def resolve_bound_thread(self, user: G180User, conversation_id: str) -> dict[str, str]:
        script = (
            "import json, sys\n"
            "from pathlib import Path\n"
            "from agent_py_agent.agent.conversation.store_layout import ConversationStorage\n"
            "from agent_py_agent.agent.conversation.store_threads import ThreadStore\n"
            "from agent_py_agent.agent.user_space.home_layout import home_paths\n"
            "from agent_py_agent.agent.user_space.owner_resolver import (\n"
            "    OwnerIdentity, home_paths_with_owner, resolve_owner_home,\n"
            ")\n"
            "from agent_py_agent.agent.user_space.runtime_paths import runtime_paths_for_agent\n"
            "args = json.load(sys.stdin)\n"
            "agent_home = Path(args['agent_home'])\n"
            "owner = OwnerIdentity(args['provider'], args['owner_kind'], args['owner_id'])\n"
            "main_home = home_paths(agent_home)\n"
            "owner_home = resolve_owner_home(agent_home, owner)\n"
            "scoped_home = home_paths_with_owner(main_home, owner_home)\n"
            "conv_root = runtime_paths_for_agent(None, owner_home.home_dir, scoped_home)[\n"
            "    'conversation_workspace'\n"
            "]\n"
            "storage = ConversationStorage(conv_root, initialize=False)\n"
            "threads = ThreadStore(storage)\n"
            "thread, err = threads.resolve_report(\n"
            "    channel=args['channel'],\n"
            "    channel_conversation_id=args['conversation_id'],\n"
            "    channel_user_id=args['user_id'],\n"
            ")\n"
            "assert thread is not None and not err, (thread, err)\n"
            "tid = str(thread.thread_id)\n"
            "tpath = str(Path(conv_root) / 'threads' / f'{tid}.json')\n"
            "print(json.dumps({'thread_id': tid, 'thread_path': tpath,"
            " 'owner_home': str(owner_home.home_dir)}))\n"
        )
        return self.run_helper_json(
            script,
            {
                "agent_home": str(self.agent_home),
                "provider": user.owner.provider,
                "owner_kind": user.owner.owner_kind,
                "owner_id": user.owner.owner_id,
                "channel": user.channel,
                "conversation_id": conversation_id,
                "user_id": user.user_id,
            },
        )

    def corrupt_thread_snapshot(self, user: G180User, conversation_id: str) -> dict[str, str]:
        info = self.resolve_bound_thread(user, conversation_id)
        tid = info["thread_id"]
        time.sleep(0.025)
        db_path = Path(info["owner_home"]) / "runtime.db"
        corrupted_where = ""
        if db_path.is_file():
            conn = sqlite3.connect(str(db_path), timeout=15.0)
            try:
                has_kept = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kept_files'"
                ).fetchone()
                if has_kept is not None:
                    cur = conn.execute(
                        "UPDATE kept_files "
                        "SET body = ?, mtime_ns = mtime_ns + 25000000, revision = revision + 1 "
                        "WHERE family IN ('user_conv_thread', 'user_ws_conv_thread') "
                        "  AND (key = ? OR key LIKE ?)",
                        (b"\x89BAD_PACKED_THREAD_SNAPSHOT\x00\xff", f"{tid}.json", f"%/{tid}.json"),
                    )
                    if cur.rowcount == 1:
                        conn.execute(
                            "UPDATE kept_families SET changes = changes + 1 "
                            "WHERE family IN ('user_conv_thread', 'user_ws_conv_thread')"
                        )
                        conn.commit()
                        corrupted_where = "kept_files"
            finally:
                conn.close()
        if not corrupted_where:
            thread_file = Path(info["thread_path"])
            assert thread_file.is_file(), f"未找到 kept_files 行且缺少磁盘会话文件: {thread_file}"
            thread_file.write_bytes(b"{broken-thread-snapshot")
            corrupted_where = "json_file"
        return {**info, "corrupted_where": corrupted_where}

    def create_monitor_job(
        self,
        user: G180User,
        *,
        thread_id: str,
        token: str,
        delay_seconds: float = 1.2,
    ) -> str:
        script = (
            "import json, sys, time\n"
            "from pathlib import Path\n"
            "try:\n"
            "    from agent_py_agent.agent.user_space import kept_files\n"
            "    kept_files.declare_writable_process()\n"
            "except ImportError:\n"
            "    pass\n"
            "from agent_py_agent.agent.scheduler.due_index import SchedulerDueIndex\n"
            "from agent_py_agent.agent.scheduler.repository import (\n"
            "    SchedulerJobCreateRequest, SchedulerRepository,\n"
            ")\n"
            "from agent_py_agent.agent.user_space.home_layout import home_paths\n"
            "from agent_py_agent.agent.user_space.owner_resolver import (\n"
            "    OwnerIdentity, resolve_owner_home,\n"
            ")\n"
            "args = json.load(sys.stdin)\n"
            "agent_home = Path(args['agent_home'])\n"
            "owner = OwnerIdentity(args['provider'], args['owner_kind'], args['owner_id'])\n"
            "main_home = home_paths(agent_home)\n"
            "owner_home = resolve_owner_home(agent_home, owner)\n"
            "repo = SchedulerRepository(\n"
            "    owner_home.scheduler_dir,\n"
            "    owner_provider=owner.provider,\n"
            "    owner_kind=owner.owner_kind,\n"
            "    owner_id=owner_home.owner_id,\n"
            "    due_owner_id=owner.owner_id,\n"
            "    default_timezone='UTC',\n"
            "    due_index=SchedulerDueIndex(\n"
            "        main_home.global_index_dir / 'scheduler_due.sqlite3'\n"
            "    ),\n"
            ")\n"
            "now = time.time()\n"
            "req = SchedulerJobCreateRequest(\n"
            "    name=args['name'],\n"
            "    prompt=f'定时监控巡检 {args[\"token\"]}',\n"
            "    schedule={\n"
            "        'kind': 'every',\n"
            "        'every_seconds': 60,\n"
            "        'anchor_at': now + float(args['delay_seconds']),\n"
            "        'timezone': 'UTC',\n"
            "    },\n"
            "    thread_id=args['thread_id'],\n"
            "    delivery={'mode': 'none'},\n"
            "    now=now,\n"
            "    source_request_id=args['source_request_id'],\n"
            ")\n"
            "job, _ = repo.create_job(req)\n"
            "print(json.dumps({'job_id': str(job['job_id'])}))\n"
        )
        res = self.run_helper_json(
            script,
            {
                "agent_home": str(self.agent_home),
                "provider": user.owner.provider,
                "owner_kind": user.owner.owner_kind,
                "owner_id": user.owner.owner_id,
                "name": f"g180-mon-{token.lower()}",
                "token": token,
                "delay_seconds": delay_seconds,
                "thread_id": thread_id,
                "source_request_id": f"g180-src-{token.lower()}",
            },
        )
        return str(res["job_id"])

    def poll_monitor_history(self, user: G180User, job_id: str) -> dict[str, Any]:
        script = (
            "import json, sys\n"
            "from pathlib import Path\n"
            "from agent_py_agent.agent.scheduler.due_index import SchedulerDueIndex\n"
            "from agent_py_agent.agent.scheduler.repository import SchedulerRepository\n"
            "from agent_py_agent.agent.user_space.home_layout import home_paths\n"
            "from agent_py_agent.agent.user_space.owner_resolver import (\n"
            "    OwnerIdentity, resolve_owner_home,\n"
            ")\n"
            "args = json.load(sys.stdin)\n"
            "agent_home = Path(args['agent_home'])\n"
            "owner = OwnerIdentity(args['provider'], args['owner_kind'], args['owner_id'])\n"
            "main_home = home_paths(agent_home)\n"
            "owner_home = resolve_owner_home(agent_home, owner)\n"
            "repo = SchedulerRepository(\n"
            "    owner_home.scheduler_dir,\n"
            "    owner_provider=owner.provider,\n"
            "    owner_kind=owner.owner_kind,\n"
            "    owner_id=owner_home.owner_id,\n"
            "    due_owner_id=owner.owner_id,\n"
            "    default_timezone='UTC',\n"
            "    due_index=SchedulerDueIndex(\n"
            "        main_home.global_index_dir / 'scheduler_due.sqlite3'\n"
            "    ),\n"
            ")\n"
            "history, errors = repo.history(job_id=args['job_id'], limit=5)\n"
            "print(json.dumps({'history': history, 'errors': errors}))\n"
        )
        return self.run_helper_json(
            script,
            {
                "agent_home": str(self.agent_home),
                "provider": user.owner.provider,
                "owner_kind": user.owner.owner_kind,
                "owner_id": user.owner.owner_id,
                "job_id": job_id,
            },
        )


class G180ChannelRig:
    """把真实 ChannelManager 接到真实 Gateway 子进程端口，模拟飞书消息进出。"""

    def __init__(self, harness: G180GatewayHarness, state_dir: Path) -> None:
        self.harness = harness
        self.state_dir = state_dir
        self.manager = ChannelManager(
            gateway_port=harness.port,
            delivery_state_dir=state_dir,
            delivery_poll_interval=0.04,
            progress_render_kind="text",
        )
        self.manager._reply_poll_client.credentials = GatewayClientCredentials(harness.agent_home)
        self.adapter = G180FeishuAdapter()
        self.manager.register_adapter(self.adapter)
        self._msg_seq = 0

    def start(self) -> None:
        self.manager.start_all()

    def stop(self) -> None:
        self.manager.stop_all()

    def send_feishu_and_wait_reply(
        self,
        *,
        user_id: str,
        conversation_id: str,
        content: str,
        chat_type: str = "p2p",
        timeout: float = 30.0,
    ) -> tuple[str, OutgoingMessage]:
        self._msg_seq += 1
        before = self.adapter.snapshot_len()
        msg = IncomingMessage(
            channel="feishu",
            user_id=user_id,
            content=content,
            message_id=f"om_g180_{self._msg_seq}_{uuid.uuid4().hex[:6]}",
            conversation_id=conversation_id,
            metadata={
                "feishu_chat_type": chat_type,
                "feishu_chat_id": conversation_id.split(":", 1)[0],
            },
        )
        assert self.manager.route_message(msg) is True

        def _got_reply():
            calls = self.adapter.calls_since(before)
            return calls[-1] if calls else None

        return _wait_until(
            _got_reply,
            timeout=timeout,
            interval=0.04,
            desc=f"飞书收到回复 ({conversation_id}: {content!r})",
        )


@contextlib.contextmanager
def _running_g180_env(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory):
    ctrl_dir = tmp_path_factory.mktemp("g180_ctrl")
    code_root = Path(agent_py_agent.__file__).resolve().parents[1]
    jia = G180User(
        name="jia",
        user_id="ou_jia_180",
        channel="feishu",
        conversation_id="oc_p2p_damaged",
        owner=OwnerIdentity(provider="feishu", owner_kind="user", owner_id="ou_jia_180"),
    )
    mock_llm = G180MockLLMServer()
    mock_llm.start()
    harness = G180GatewayHarness(
        agent_home=tmp_path,
        ctrl_dir=ctrl_dir,
        code_root=code_root,
        mock_llm=mock_llm,
        users=(jia,),
    )
    rig: G180ChannelRig | None = None
    try:
        harness.start()
        rig = G180ChannelRig(harness, ctrl_dir / "delivery_state")
        rig.start()
        yield harness, rig, jia
    finally:
        if rig is not None:
            rig.stop()
        harness.stop_gracefully()
        mock_llm.close()


def test_feishu_user_walks_out_via_group_chat_after_thread_damage(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """会话快照坏了以后：核对飞书原会话 409 文案、/new 卡住文案及冷重启 503，验证换到群聊说话能正常走出来。"""
    with _running_g180_env(tmp_path, tmp_path_factory) as (harness, rig, jia):
        tok_d1 = "TOK_G180_DAMAGED_BASE1"
        target_1, out_1 = rig.send_feishu_and_wait_reply(
            user_id=jia.user_id,
            conversation_id="oc_p2p_damaged",
            content=f"第一句 {tok_d1}",
            chat_type="p2p",
        )
        assert target_1 == jia.user_id and f"G180_REPLY[{tok_d1}]" in out_1.content

        expected_owner_dir = tmp_path / "owners" / "providers" / "feishu" / "users" / jia.user_id
        assert expected_owner_dir.is_dir()

        damaged_info = harness.corrupt_thread_snapshot(jia, "oc_p2p_damaged")
        assert damaged_info["corrupted_where"] in {"kept_files", "json_file"}

        # 热态在原受损会话说话：Gateway 返回 409 IDEMPOTENCY_CONFLICT，适配器翻成冲突提示
        raw_ask_status, raw_ask_body = harness.http_json(
            "POST",
            "/ask",
            jia,
            {
                "kind": "ask",
                "prompt": "direct probe",
                "conversation_id": "oc_p2p_damaged",
                "channel_conversation_id": "oc_p2p_damaged",
                "metadata": {
                    "channel": "feishu",
                    "user_id": jia.user_id,
                    "message_id": "om_raw_probe_1",
                    "adapter": "feishu",
                    "channel_conversation_id": "oc_p2p_damaged",
                },
            },
        )
        assert raw_ask_status == 409
        assert raw_ask_body.get("error") == "route thread binding is unreadable"
        assert raw_ask_body.get("error_code") == "IDEMPOTENCY_CONFLICT"

        _, damaged_reply = rig.send_feishu_and_wait_reply(
            user_id=jia.user_id,
            conversation_id="oc_p2p_damaged",
            content="坏了以后再问一句",
            chat_type="p2p",
        )
        assert damaged_reply.content == (
            "本次提交未受理（IDEMPOTENCY_CONFLICT）。消息标识与现有记录冲突，系统没有再次处理。"
        )

        # 在原受损会话发 /new：control_service 报 THREAD_BINDING_UNAVAILABLE，未切换
        _, new_cmd_reply = rig.send_feishu_and_wait_reply(
            user_id=jia.user_id,
            conversation_id="oc_p2p_damaged",
            content="/new",
            chat_type="p2p",
        )
        assert new_cmd_reply.content == "会话绑定不可读，未切换。"

        # 突围路径（能走出来）：同一个人在飞书群聊说话完全正常
        tok_grp = "TOK_G180_GROUP_WALKOUT"
        grp_target, grp_reply = rig.send_feishu_and_wait_reply(
            user_id=jia.user_id,
            conversation_id="oc_group_walkout",
            content=f"群里正常说话 {tok_grp}",
            chat_type="group",
        )
        assert grp_target == "oc_group_walkout"
        assert f"G180_REPLY[{tok_grp}]" in grp_reply.content

        # 重启 Gateway 子进程：原坏会话说话仍为 409 IDEMPOTENCY_CONFLICT、/new 仍未切换；群聊继续正常对话
        rig.stop()
        harness.stop_gracefully()
        harness.start()
        rig_after = G180ChannelRig(harness, harness.ctrl_dir / "delivery_state_after")
        rig_after.start()
        try:
            tok_post_grp = "TOK_G180_RESTART_GRP"
            post_grp_target, post_grp_reply = rig_after.send_feishu_and_wait_reply(
                user_id=jia.user_id,
                conversation_id="oc_group_walkout",
                content=f"重启后群里继续说话 {tok_post_grp}",
                chat_type="group",
            )
            assert post_grp_target == "oc_group_walkout"
            assert f"G180_REPLY[{tok_post_grp}]" in post_grp_reply.content

            probe = {
                "kind": "ask",
                "prompt": "after restart probe",
                "conversation_id": "oc_p2p_damaged",
                "channel_conversation_id": "oc_p2p_damaged",
                "metadata": {
                    "channel": "feishu",
                    "user_id": jia.user_id,
                    "message_id": "om_restart_probe_1",
                    "adapter": "feishu",
                    "channel_conversation_id": "oc_p2p_damaged",
                },
            }
            post_status, post_body = harness.http_json("POST", "/ask", jia, probe)
            # 重启后坏会话两版都不受理，先读到哪条坏记录就说哪条：说收件记录不可用（503）时适配器会一直重试，
            # 三分钟后才告诉用户，这里不等。
            refused = post_status, post_body.get("error"), post_body.get("error_code")
            assert refused in (
                (409, "route thread binding is unreadable", "IDEMPOTENCY_CONFLICT"),
                (503, "gateway input receipt is temporarily unavailable", "DataCorruptionError"),
            )
            if post_status == 409:
                _, post_damaged_reply = rig_after.send_feishu_and_wait_reply(
                    user_id=jia.user_id,
                    conversation_id="oc_p2p_damaged",
                    content="重启后再试原私聊",
                    chat_type="p2p",
                )
                assert post_damaged_reply.content == (
                    "本次提交未受理（IDEMPOTENCY_CONFLICT）。消息标识与现有记录冲突，系统没有再次处理。"
                )

                _, post_new_reply = rig_after.send_feishu_and_wait_reply(
                    user_id=jia.user_id,
                    conversation_id="oc_p2p_damaged",
                    content="/new",
                    chat_type="p2p",
                )
                assert post_new_reply.content == "会话绑定不可读，未切换。"
        finally:
            rig_after.stop()


def test_feishu_user_walks_out_via_other_conversation_and_checks_session_list(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """同一个飞书用户在别的会话说话与发 /new 都能走出来；核对飞书 /sessions 与 /client/history 列表可见性。"""
    with _running_g180_env(tmp_path, tmp_path_factory) as (harness, rig, jia):
        tok_d1 = "TOK_G180_CONV1_BASE"
        _, out_d1 = rig.send_feishu_and_wait_reply(
            user_id=jia.user_id,
            conversation_id="oc_p2p_damaged",
            content=f"第一条会话 {tok_d1}",
            chat_type="p2p",
        )
        assert f"G180_REPLY[{tok_d1}]" in out_d1.content

        tok_h1 = "TOK_G180_CONV2_BASE"
        _, out_h1 = rig.send_feishu_and_wait_reply(
            user_id=jia.user_id,
            conversation_id="oc_p2p_other",
            content=f"另一条会话 {tok_h1}",
            chat_type="p2p",
        )
        assert f"G180_REPLY[{tok_h1}]" in out_h1.content

        healthy_tid = harness.resolve_bound_thread(jia, "oc_p2p_other")["thread_id"]
        damaged_tid = harness.corrupt_thread_snapshot(jia, "oc_p2p_damaged")["thread_id"]
        assert damaged_tid != healthy_tid

        # 突围路径：同一个人在另一条会话（如另一个窗口/话题）正常对话，发 /new 也能正常切到新会话并继续对话
        tok_h2 = "TOK_G180_OTHER_TALK"
        other_target, other_reply = rig.send_feishu_and_wait_reply(
            user_id=jia.user_id,
            conversation_id="oc_p2p_other",
            content=f"坏了一条不影响另一条 {tok_h2}",
            chat_type="p2p",
        )
        assert other_target == jia.user_id
        assert f"G180_REPLY[{tok_h2}]" in other_reply.content

        _, other_new_reply = rig.send_feishu_and_wait_reply(
            user_id=jia.user_id,
            conversation_id="oc_p2p_other",
            content="/new",
            chat_type="p2p",
        )
        rotated_tid = harness.resolve_bound_thread(jia, "oc_p2p_other")["thread_id"]
        assert rotated_tid != healthy_tid
        assert rotated_tid != damaged_tid
        assert "新会话" in other_new_reply.content or rotated_tid in other_new_reply.content

        tok_h3 = "TOK_G180_AFTER_NEW_TALK"
        _, after_new_reply = rig.send_feishu_and_wait_reply(
            user_id=jia.user_id,
            conversation_id="oc_p2p_other",
            content=f"切新会话后说话 {tok_h3}",
            chat_type="p2p",
        )
        assert f"G180_REPLY[{tok_h3}]" in after_new_reply.content

        # 会话列表核对 1：飞书里发 /sessions，好会话（含 /new 之前的归档会话与新会话）可见，坏会话不在列表里
        _, sessions_cmd_reply = rig.send_feishu_and_wait_reply(
            user_id=jia.user_id,
            conversation_id="oc_p2p_other",
            content="/sessions",
            chat_type="p2p",
        )
        assert healthy_tid in sessions_cmd_reply.content
        assert rotated_tid in sessions_cmd_reply.content
        assert damaged_tid not in sessions_cmd_reply.content

        # 会话列表核对 2：客户端 HTTP 会话列表 POST /client/history (operation=list)
        hist_status, hist_body = harness.http_json(
            "POST", "/client/history", jia, {"operation": "list", "limit": 50}
        )
        assert hist_status == 200 and hist_body.get("ok") is True
        listed_tids = [str(item.get("thread_id") or "") for item in (hist_body.get("items") or [])]
        error_convs = [
            str(err.get("conversation_id") or "") for err in (hist_body.get("load_errors") or [])
        ]
        assert rotated_tid in listed_tids
        assert damaged_tid not in listed_tids
        assert "oc_p2p_damaged" in error_convs
        assert hist_body.get("coverage") == "partial"


def test_feishu_user_scheduled_monitor_runs_despite_damaged_thread(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """同一个飞书用户某条会话快照坏了以后：正常会话上的定时监控按时照跑，不被同用户的坏会话拖累。"""
    with _running_g180_env(tmp_path, tmp_path_factory) as (harness, rig, jia):
        tok_bad = "TOK_G180_MON_BADCONV"
        _, r_bad = rig.send_feishu_and_wait_reply(
            user_id=jia.user_id,
            conversation_id="oc_p2p_damaged_mon",
            content=f"坏会话基线 {tok_bad}",
            chat_type="p2p",
        )
        assert f"G180_REPLY[{tok_bad}]" in r_bad.content

        tok_good = "TOK_G180_MON_GOODCONV"
        _, r_good = rig.send_feishu_and_wait_reply(
            user_id=jia.user_id,
            conversation_id="oc_p2p_healthy_mon",
            content=f"好会话基线 {tok_good}",
            chat_type="p2p",
        )
        assert f"G180_REPLY[{tok_good}]" in r_good.content

        good_tid = harness.resolve_bound_thread(jia, "oc_p2p_healthy_mon")["thread_id"]
        bad_info = harness.corrupt_thread_snapshot(jia, "oc_p2p_damaged_mon")
        bad_tid = bad_info["thread_id"]

        mon_good_tok = "TOK_G180_SCHED_GOOD"
        mon_bad_tok = "TOK_G180_SCHED_BAD"
        good_job_id = harness.create_monitor_job(
            jia, thread_id=good_tid, token=mon_good_tok, delay_seconds=1.0
        )
        bad_job_id = harness.create_monitor_job(
            jia, thread_id=bad_tid, token=mon_bad_tok, delay_seconds=1.0
        )

        def _good_finished():
            polled = harness.poll_monitor_history(jia, good_job_id)
            for row in polled["history"]:
                if row.get("status") == "done":
                    return row
            return None

        good_run = _wait_until(
            _good_finished,
            timeout=40.0,
            interval=0.25,
            desc=f"正常会话监控 {good_job_id} 按时跑完",
        )
        assert good_run["status"] == "done"

        # 源会话自身已坏且未配显式兜底目标的监控在 prepare_execution 因“定时来源会话不可用”无法完成 done，
        # 但绝不阻塞同一用户其他正常监控
        bad_polled = harness.poll_monitor_history(jia, bad_job_id)
        assert all(row.get("status") != "done" for row in bad_polled["history"])
