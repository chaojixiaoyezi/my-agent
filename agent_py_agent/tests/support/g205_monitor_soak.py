"""G205 监控长稳与重启演练共享夹具：真实 Gateway 子进程 + 本地回环假模型 + 本地回环假飞书。

同时兼容新版（kept_files SQLite）与线上基线版（g172-old 磁盘文件布局），不修改产品代码，
不切回旧文件布局，不访问真实飞书、真实模型或真实网络。
"""

from __future__ import annotations

import contextlib
import http.client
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
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import agent_py_agent
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.settings.model_profiles import execute_model_profile_operation
from agent_py_agent.tests.support.ci_authenticated_gateway import authenticated_headers

_TERMINAL_STATUSES = frozenset({"done", "failed", "cancelled", "interrupted", "work_pending"})
_PROFILE_ID = "7a1d5b9c-4e20-4c6a-9f81-205000000001"
_PROBE_TOOL_NAME = "my_agent_capability_probe"
_MON_TAG_RE = re.compile(r"\[G205_MON:([A-Za-z0-9_.-]+)\]")
_DELIVERY_TAG_RE = re.compile(r"G205_DELIVERY\[([A-Za-z0-9_.-]+)\]")

_FEISHU_SITECUSTOMIZE = r"""
import os

_base = os.environ.get("G205_FAKE_FEISHU_BASE", "").strip()
if _base:
    from agent_py_agent.agent.adapter import feishu as _feishu_mod
    _feishu_mod._FEIHSU_API_BASE = _base
"""


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _close_kept_connections(root: Path, scope: str) -> None:
    try:
        from agent_py_agent.agent.user_space import kept_files
    except ImportError:
        return
    kept_files.close_connections(root, scope=scope)


@contextlib.contextmanager
def memory_disk_dir(fallback: Path, prefix: str = "g205_soak_"):
    """优先在测试机内存盘 /dev/shm 下创建独立工作目录，退出时清理；不可用时退回 fallback。"""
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


@dataclass(frozen=True)
class FeishuDeliveryRecord:
    seq: int
    received_at: float
    receive_id: str
    receive_id_type: str
    uuid_key: str
    message_id: str
    duplicated_uuid: bool
    mon_tag: str
    content: str


class G205FakeFeishuServer:
    """本地回环假飞书 HTTP 服务：受理 token 认证与消息投递，并记录全部送达明细。"""

    def __init__(self, app_id: str = "cli_g205_agent", app_secret: str = "g205-agent-secret") -> None:
        self.app_id = app_id
        self.app_secret = app_secret
        self._lock = threading.Lock()
        self.deliveries: list[FeishuDeliveryRecord] = []
        self.auth_count = 0
        self._uuids: dict[str, str] = {}
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def api_base(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{self._server.server_port}/open-apis"

    def snapshot_deliveries(self) -> list[FeishuDeliveryRecord]:
        with self._lock:
            return list(self.deliveries)

    def start(self) -> None:
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                url = urlsplit(self.path)
                path = url.path.removeprefix("/open-apis")
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                body = json.loads(raw.decode("utf-8", errors="replace") or "{}")

                if path.startswith("/auth/"):
                    if body.get("app_id") == outer.app_id and body.get("app_secret") == outer.app_secret:
                        with outer._lock:
                            outer.auth_count += 1
                        resp = {"code": 0, "tenant_access_token": f"t-{outer.app_id}", "expire": 7200}
                    else:
                        resp = {"code": 10014, "msg": "app secret invalid"}
                    self._write_json(200, resp)
                    return

                if path == "/im/v1/messages":
                    query = {k: v[0] for k, v in parse_qs(url.query).items()}
                    receive_id = str(body.get("receive_id") or "")
                    receive_id_type = str(query.get("receive_id_type") or "")
                    uuid_key = str(body.get("uuid") or "")
                    content_str = str(body.get("content") or "")
                    m_tag = _DELIVERY_TAG_RE.search(content_str)
                    mon_tag = m_tag.group(1) if m_tag else ""
                    now = time.time()
                    with outer._lock:
                        if uuid_key and uuid_key in outer._uuids:
                            msg_id = outer._uuids[uuid_key]
                            duplicated = True
                        else:
                            msg_id = f"om_g205_{len(outer._uuids) + 1:06d}"
                            if uuid_key:
                                outer._uuids[uuid_key] = msg_id
                            duplicated = False
                        outer.deliveries.append(
                            FeishuDeliveryRecord(
                                seq=len(outer.deliveries) + 1,
                                received_at=now,
                                receive_id=receive_id,
                                receive_id_type=receive_id_type,
                                uuid_key=uuid_key,
                                message_id=msg_id,
                                duplicated_uuid=duplicated,
                                mon_tag=mon_tag,
                                content=content_str,
                            )
                        )
                    self._write_json(200, {"code": 0, "data": {"message_id": msg_id, "chat_id": f"oc_{receive_id}"}})
                    return

                self._write_json(404, {"code": 99991400, "msg": f"unknown path {path}"})

            def _write_json(self, status: int, payload: dict[str, Any]) -> None:
                data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                    self.wfile.write(data)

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


class G205MockLLMServer:
    """本地回环 OpenAI 兼容假模型：应答能力探针、监控巡检、动态调度修改与并发闲聊。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.call_count = 0
        self.created_job_ids: dict[str, str] = {}
        self.cmd_tool_outputs: dict[str, str] = {}
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def api_base(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{self._server.server_port}/v1"

    def _build_reply(self, req: dict[str, Any]) -> tuple[dict[str, Any], str]:
        messages = [m for m in (req.get("messages") or []) if isinstance(m, dict)]
        tools_raw = [row.get("function", row) for row in (req.get("tools") or []) if isinstance(row, dict)]
        tool_names = [str(row.get("name") or "") for row in tools_raw]

        # 1. 能力探针
        if tool_names == [_PROBE_TOOL_NAME]:
            wire = json.dumps(messages, ensure_ascii=False)
            matches = re.findall(r"Call (\w+) exactly once with nonce ([0-9a-zA-Z_-]+)", wire)
            if matches:
                name, nonce = matches[-1]
                args: dict[str, Any] = {"nonce": nonce}
                descriptor = tools_raw[0].get("parameters") or tools_raw[0].get("input_schema") or {}
                if name == _PROBE_TOOL_NAME and "detail" in (descriptor.get("properties") or {}):
                    asked_matches = re.findall(
                        r"Pass these exact arguments: (\{.*?\})\. Do not answer",
                        wire.replace('\\"', '"'),
                    )
                    if asked_matches:
                        args = json.loads(asked_matches[-1])
                return (
                    {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": f"call_probe_{uuid.uuid4().hex[:8]}",
                                "type": "function",
                                "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
                            }
                        ],
                    },
                    "tool_calls",
                )

        # 找到当前轮触发的最后一条指令/监控/闲聊 user 消息，避免被同会话更早的监控消息干扰
        turn_text = ""
        turn_idx = -1
        for idx in range(len(messages) - 1, -1, -1):
            if messages[idx].get("role") != "user":
                continue
            content = str(messages[idx].get("content") or "")
            if any(
                marker in content
                for marker in (
                    "G205_CMD_UPDATE_120:",
                    "G205_CMD_PAUSE:",
                    "G205_CMD_CREATE:",
                    "G205_CHAT_PING:",
                    "[G205_MON:",
                )
            ):
                turn_text = content
                turn_idx = idx
                break
        tool_outputs = [
            str(m.get("content") or "")
            for m in (messages[turn_idx + 1 :] if turn_idx >= 0 else [])
            if m.get("role") == "tool"
        ]

        # 2. 动态修改指令（update / pause / create）
        if "G205_CMD_UPDATE_120:" in turn_text:
            job_id = turn_text.split("G205_CMD_UPDATE_120:", 1)[1].strip().split()[0]
            if not tool_outputs:
                return self._tool_call(
                    "schedule",
                    {
                        "action": "update",
                        "job_id": job_id,
                        "schedule_kind": "every",
                        "every_seconds": 120,
                        "description": "第2分钟起改为每2分钟执行一次巡检。",
                    },
                )
            with self._lock:
                self.cmd_tool_outputs[f"update:{job_id}"] = tool_outputs[-1]
            return {"role": "assistant", "content": f"G205_UPDATED_OK:{job_id}"}, "stop"

        if "G205_CMD_PAUSE:" in turn_text:
            job_id = turn_text.split("G205_CMD_PAUSE:", 1)[1].strip().split()[0]
            if not tool_outputs:
                return self._tool_call("schedule", {"action": "pause", "job_id": job_id})
            with self._lock:
                self.cmd_tool_outputs[f"pause:{job_id}"] = tool_outputs[-1]
            return {"role": "assistant", "content": f"G205_PAUSED_OK:{job_id}"}, "stop"

        if "G205_CMD_CREATE:" in turn_text:
            tag = turn_text.split("G205_CMD_CREATE:", 1)[1].strip().split()[0]
            if not tool_outputs:
                return self._tool_call(
                    "schedule",
                    {
                        "action": "create",
                        "name": f"动态新建监控-{tag}",
                        "description": f"运行中途新建的每分钟监控 {tag}，到点通知原会话。",
                        "prompt": f"[G205_MON:{tag}] 请汇报当前巡检状态。",
                        "schedule_kind": "every",
                        "every_seconds": 60,
                        "delivery": {"mode": "origin"},
                    },
                )
            with self._lock:
                self.cmd_tool_outputs[f"create:{tag}"] = tool_outputs[-1]
            m_id = re.search(r'"job_id"\s*:\s*"([^"]+)"', tool_outputs[-1])
            new_job_id = m_id.group(1) if m_id else ""
            if new_job_id:
                with self._lock:
                    self.created_job_ids[tag] = new_job_id
            return {"role": "assistant", "content": f"G205_CREATED_OK:{tag}:{new_job_id}"}, "stop"

        # 3. 监控巡检轮次
        m_mon = _MON_TAG_RE.search(turn_text)
        if m_mon:
            tag = m_mon.group(1)
            return {"role": "assistant", "content": f"G205_DELIVERY[{tag}] 巡检正常。"}, "stop"

        # 4. 并发闲聊
        if "G205_CHAT_PING:" in turn_text:
            token = turn_text.split("G205_CHAT_PING:", 1)[1].strip().split()[0]
            return {"role": "assistant", "content": f"G205_CHAT_PONG:{token}"}, "stop"

        return {"role": "assistant", "content": "G205_OK"}, "stop"

    @staticmethod
    def _tool_call(name: str, args: dict[str, Any]) -> tuple[dict[str, Any], str]:
        return (
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": f"call_g205_{uuid.uuid4().hex[:10]}",
                        "type": "function",
                        "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
                    }
                ],
            },
            "tool_calls",
        )

    def start(self) -> None:
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                req = json.loads(raw.decode("utf-8", errors="replace") or "{}")
                with outer._lock:
                    outer.call_count += 1
                    idx = outer.call_count
                message, finish_reason = outer._build_reply(req)
                payload = {
                    "id": f"chatcmpl-g205-{idx}",
                    "object": "chat.completion",
                    "created": int(time.time()),
                    "model": "g205-fake",
                    "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
                }
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                    self.wfile.write(body)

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


@dataclass
class MonitorSpec:
    tag: str
    user_id: str
    chat_id: str
    owner_home: Path
    sched_root: Path
    job_id: str
    anchor_at: float
    every_seconds: int = 60
    run_timeout_seconds: int = 0
    role: str = "steady"  # steady | update_120 | pause | created_mid | timeout
    created_at_wall: float = 0.0
    updated_at_wall: float = 0.0
    paused_at_wall: float = 0.0


@dataclass(frozen=True)
class SoakConfig:
    label: str
    feishu_user_count: int
    monitors_per_user: int
    chatter_user_count: int
    duration_seconds: float
    update_at_seconds: float
    pause_at_seconds: float
    graceful_restart_at_seconds: float
    create_at_seconds: float
    kill9_restart_at_seconds: float | None
    chatter_interval_seconds: float = 10.0
    first_round_lead_seconds: float = 8.0
    stagger_span_seconds: float = 58.0


class G205GatewayProcess:
    """管理真实 `agent_py_agent gateway run` 子进程的启动、正常重启、SIGKILL 与 HTTP 交互。"""

    def __init__(
        self,
        root: Path,
        mock_llm: G205MockLLMServer,
        fake_feishu: G205FakeFeishuServer,
    ) -> None:
        self.root = root
        self.mock_llm = mock_llm
        self.fake_feishu = fake_feishu
        self.port = _free_port()
        self.agent_home = root / "agent_home"
        self.proc_home = root / "proc_home"
        self.workspace = root / "workspace"
        self.site_dir = root / "_sitecustomize"
        self.config_path = root / "agent.yaml"
        self.proc: subprocess.Popen[bytes] | None = None
        self._log_file: Any = None
        self.run_index = 0
        self._prepare_files()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def current_log_path(self) -> Path:
        return self.root / f"gateway_run_{self.run_index}.log"

    def _prepare_files(self) -> None:
        self.agent_home.mkdir(parents=True, exist_ok=True)
        self.proc_home.mkdir(parents=True, exist_ok=True)
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.site_dir.mkdir(parents=True, exist_ok=True)
        (self.site_dir / "sitecustomize.py").write_text(_FEISHU_SITECUSTOMIZE, encoding="utf-8")
        cfg = {
            "my_agent_home": str(self.agent_home),
            "workspace_root": str(self.workspace),
            "gateway_port": self.port,
            "gateway_bind_host": "127.0.0.1",
            "model_backend": "openai_compatible",
            "model_name": "g205-fake",
            "api_base": self.mock_llm.api_base,
            "api_key": "g205-test-key",
            "model_context_window_tokens": 96000,
            "stream_enabled": False,
            "enable_tools": True,
            "enable_plugins": False,
            "enable_self_learning": False,
            "enable_decision_model": False,
            "home_context_enabled": False,
            "memory_curator_enabled": False,
            "business_spaces_enabled": False,
            "enable_subagents": False,
            "gateway_per_user_owner_scoping": True,
            "gateway_max_workers": 8,
            "gateway_user_inflight_limit": 4,
            "feishu_app_id": self.fake_feishu.app_id,
            "feishu_app_secret": self.fake_feishu.app_secret,
            "feishu_session_lock_enabled": False,
        }
        self.config_path.write_text(
            "\n".join(f"{k}: {json.dumps(v, ensure_ascii=False)}" for k, v in cfg.items()) + "\n",
            encoding="utf-8",
        )

    def start(self, *, timeout: float = 90.0) -> float:
        self.run_index += 1
        repo_root = str(Path(agent_py_agent.__file__).resolve().parents[1])
        py_paths = [str(self.site_dir), repo_root]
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
        env["G205_FAKE_FEISHU_BASE"] = self.fake_feishu.api_base
        env.pop("MY_AGENT_HOSTING_GATEWAY_PID", None)

        self._log_file = self.current_log_path.open("wb")
        gil = ("-X", "gil=0") if getattr(sys, "_is_gil_enabled", lambda: True)() is False else ()
        cmd = [sys.executable, *gil, "-m", "agent_py_agent", "--config", str(self.config_path), "gateway", "run"]
        self.proc = subprocess.Popen(
            cmd,
            cwd=self.workspace,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=self._log_file,
            stderr=subprocess.STDOUT,
            close_fds=True,
            start_new_session=True,
        )
        return self._wait_ready(timeout=timeout)

    def _wait_ready(self, *, timeout: float = 90.0) -> float:
        assert self.proc is not None
        pid = self.proc.pid
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                tail = self.current_log_path.read_text(encoding="utf-8", errors="replace")[-3000:]
                raise AssertionError(f"gateway exited early rc={self.proc.returncode}:\n{tail}")
            conn = None
            try:
                conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=1.0)
                conn.request("GET", "/status")
                resp = conn.getresponse()
                raw = resp.read()
                if resp.status == 200:
                    data = json.loads(raw.decode("utf-8", errors="replace"))
                    if data.get("status") == "running" and data.get("pid") == pid:
                        return time.time()
            except (OSError, http.client.HTTPException, ValueError):
                pass
            finally:
                if conn is not None:
                    conn.close()
            time.sleep(0.1)
        tail = self.current_log_path.read_text(encoding="utf-8", errors="replace")[-3000:]
        raise AssertionError(f"gateway pid={pid} not ready within {timeout}s:\n{tail}")

    def stop_gracefully(self, *, timeout: float = 30.0) -> None:
        if self.proc is not None:
            pid = self.proc.pid
            if self.proc.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    self.proc.send_signal(signal.SIGTERM)
                try:
                    self.proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(pid, signal.SIGKILL)
                    self.proc.wait(timeout=15.0)
            self.proc = None
        if self._log_file is not None:
            self._log_file.close()
            self._log_file = None

    def kill_9(self) -> None:
        if self.proc is not None:
            pid = self.proc.pid
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
            self.proc.wait(timeout=15.0)
            with contextlib.suppress(ProcessLookupError):
                os.killpg(pid, signal.SIGKILL)
            self.proc = None
        if self._log_file is not None:
            self._log_file.close()
            self._log_file = None

    def ask_feishu(
        self,
        user_id: str,
        chat_id: str,
        goal: str,
        *,
        timeout: float = 45.0,
    ) -> tuple[int, dict[str, Any]]:
        headers = authenticated_headers(self.agent_home, user=user_id, channel="feishu")
        headers["Content-Type"] = "application/json"
        payload = {
            "goal": goal,
            "conversation_id": chat_id,
            "metadata": {"message_id": f"msg-g205-{uuid.uuid4().hex[:8]}"},
        }
        req = urllib.request.Request(
            f"{self.base_url}/ask",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20.0) as resp:
                status = resp.status
                body = json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace") if exc.fp is not None else ""
            return exc.code, {"raw": raw}
        if status not in (200, 202):
            return status, body
        request_id = str(body.get("request_id") or "").strip()
        if not request_id:
            return status, body
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            poll_req = urllib.request.Request(f"{self.base_url}/result/{request_id}", headers=headers, method="GET")
            try:
                with urllib.request.urlopen(poll_req, timeout=10.0) as resp:
                    p_body = json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
                    if resp.status == 200 and str(p_body.get("status") or "") in _TERMINAL_STATUSES:
                        return 200, p_body
            except urllib.error.HTTPError as exc:
                if exc.code >= 400 and exc.code != 404:
                    return exc.code, {"raw": exc.read().decode("utf-8", errors="replace")}
            except OSError:
                return 503, {"error": "gateway_restarting"}
            time.sleep(0.08)
        return 504, {"error": f"poll timeout for {request_id}"}


def _seed_shared_model_profile(workspace: Path, agent_home: Path, endpoint: str) -> None:
    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            my_agent_home=str(agent_home),
            my_agent_owner_provider="local",
            my_agent_owner_kind="main",
            my_agent_owner_id="main",
            enable_plugins=False,
            home_context_enabled=False,
            memory_curator_enabled=False,
            enable_subagents=False,
            stream_enabled=False,
        ),
        workspace,
    )
    assert execute_model_profile_operation(
        agent,
        "add",
        {
            "profile_id": _PROFILE_ID,
            "profile": {
                "model_backend": "openai_compatible",
                "model_name": "g205-fake",
                "api_base": endpoint,
                "api_key": "g205-test-key",
                "model_context_window_tokens": 96000,
            },
        },
    )["ok"]
    assert execute_model_profile_operation(agent, "set_default", {"profile_id": _PROFILE_ID})["ok"]
    assert execute_model_profile_operation(agent, "set_shared", {"profile_id": _PROFILE_ID, "enabled": True})["ok"]
    assert execute_model_profile_operation(agent, "set_initial", {"profile_id": _PROFILE_ID})["ok"]
    _close_kept_connections(agent.home_paths.owner_home_dir, scope="user")


def _seed_feishu_monitors(
    workspace: Path,
    agent_home: Path,
    cfg: SoakConfig,
    base_wall: float,
) -> list[MonitorSpec]:
    total = cfg.feishu_user_count * cfg.monitors_per_user
    specs: list[MonitorSpec] = []
    mon_idx = 0
    for u_idx in range(1, cfg.feishu_user_count + 1):
        uid = f"ou_g205_u{u_idx:02d}"
        chat_id = f"oc_g205_u{u_idx:02d}"
        agent = SimpleAgent(
            AgentConfig(
                model_backend="echo",
                my_agent_home=str(agent_home),
                my_agent_owner_provider="feishu",
                my_agent_owner_kind="user",
                my_agent_owner_id=uid,
                enable_plugins=False,
                home_context_enabled=False,
                memory_curator_enabled=False,
                enable_subagents=False,
                stream_enabled=False,
            ),
            workspace,
        )
        owner_home = agent.home_paths.owner_home_dir
        sched_root = agent.scheduler_repository.root
        thread = agent.conversation_store.threads.get_or_create(
            {
                "channel": "feishu",
                "channel_conversation_id": chat_id,
                "channel_user_id": uid,
                "canonical_user_id": uid,
                "owner_id": agent.home_paths.owner_id,
                "owner_home": str(owner_home),
            }
        )
        for slot in range(cfg.monitors_per_user):
            suffix = chr(ord("A") + slot)
            tag = f"U{u_idx:02d}_{suffix}"
            # 错开到点的秒数：使首轮分布在 base_wall + first_round_lead_seconds .. + stagger_span_seconds
            offset = (mon_idx * cfg.stagger_span_seconds) / max(1, total)
            first_due = base_wall + cfg.first_round_lead_seconds + offset
            anchor_at = first_due - 60.0
            role = "steady"
            policy: dict[str, Any] | None = None
            run_timeout_seconds = 0
            if u_idx == 1 and slot == 0:
                role = "update_120"
            elif u_idx == 2 and slot == 0:
                role = "pause"
            elif u_idx == 3 and slot == 0:
                role = "timeout"
                run_timeout_seconds = 30
                policy = {"run_timeout_seconds": run_timeout_seconds}

            job, _ = agent.scheduler_repository.create_job(
                SchedulerJobCreateRequest(
                    name=f"监控-{tag}",
                    prompt=f"[G205_MON:{tag}] 请汇报当前巡检状态。",
                    thread_id=thread.thread_id,
                    schedule={
                        "kind": "every",
                        "every_seconds": 60,
                        "timezone": "UTC",
                        "anchor_at": anchor_at,
                    },
                    delivery={"mode": "origin"},
                    policy=policy,
                    creator={"channel": "feishu", "actor_id": uid},
                    now=base_wall,
                )
            )
            specs.append(
                MonitorSpec(
                    tag=tag,
                    user_id=uid,
                    chat_id=chat_id,
                    owner_home=owner_home,
                    sched_root=sched_root,
                    job_id=str(job["job_id"]),
                    anchor_at=anchor_at,
                    every_seconds=60,
                    run_timeout_seconds=run_timeout_seconds,
                    role=role,
                    created_at_wall=base_wall,
                )
            )
            mon_idx += 1
        _close_kept_connections(owner_home, scope="user")
    _close_kept_connections(agent_home / "gateway", scope="gateway")
    return specs


def _read_history_runs(sched_root: Path, job_id: str) -> list[dict[str, Any]]:
    history_path = sched_root / "history.jsonl"
    if not history_path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in history_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and str(row.get("job_id") or "") == job_id:
            rows.append(row)
    rows.sort(key=lambda r: float(r.get("scheduled_for") or 0.0))
    return rows


def _run_actual_ts(run: dict[str, Any]) -> float:
    for key in ("started_at", "claimed_at", "created_at", "ended_at"):
        val = run.get(key)
        if isinstance(val, (int, float)) and val > 0:
            return float(val)
    return float(run.get("scheduled_for") or 0.0)


def _expected_due_slots(spec: MonitorSpec, window_end: float, *, end_margin: float = 8.0) -> list[float]:
    """计算一个监控在 [start, window_end - end_margin] 内理论上应到点的全部轮次时间。"""
    cutoff = window_end - end_margin
    slots: list[float] = []
    if spec.role == "pause" and spec.paused_at_wall > 0:
        effective_end = min(cutoff, spec.paused_at_wall - 2.0)
        t = spec.anchor_at + 60.0
        while t <= effective_end:
            slots.append(t)
            t += 60.0
        return slots

    if spec.role == "update_120" and spec.updated_at_wall > 0:
        # 改前按 60 秒计
        t = spec.anchor_at + 60.0
        while t <= min(cutoff, spec.updated_at_wall - 2.0):
            slots.append(t)
            t += 60.0
        # 改后按 120 秒计（以 updated_at_wall 之后的每 120s 轮次为准）
        t_after = spec.updated_at_wall + 120.0
        while t_after <= cutoff:
            slots.append(t_after)
            t_after += 120.0
        return slots

    if spec.role == "created_mid":
        t = spec.created_at_wall + 60.0
        while t <= cutoff:
            slots.append(t)
            t += 60.0
        return slots

    t = spec.anchor_at + float(spec.every_seconds)
    while t <= cutoff:
        slots.append(t)
        t += float(spec.every_seconds)
    return slots


def _evaluate_soak(
    specs: list[MonitorSpec],
    deliveries: list[FeishuDeliveryRecord],
    restart_windows: list[tuple[str, float, float]],
    window_end: float,
    chatter_stats: dict[str, int],
    elapsed_seconds: float,
) -> dict[str, Any]:
    deliveries_by_tag: dict[str, list[FeishuDeliveryRecord]] = {}
    for d in deliveries:
        deliveries_by_tag.setdefault(d.mon_tag, []).append(d)

    total_expected = 0
    total_actual_runs = 0
    total_deliveries_unique = 0
    total_deliveries_raw = 0
    total_missed = 0
    total_duplicate_runs = 0
    total_duplicate_deliveries = 0
    max_gap_normal = 0.0
    max_gap_before_restart = 0.0
    max_gap_between_restarts = 0.0
    max_gap_across_graceful = 0.0
    max_gap_across_kill9 = 0.0
    max_gap_after_restart = 0.0
    pause_violations: list[str] = []
    update_violations: list[str] = []
    timeout_violations: list[str] = []
    create_violations: list[str] = []
    per_monitor_issues: list[str] = []
    special_summary: dict[str, dict[str, Any]] = {}

    first_restart_start = min((start for _, start, _ in restart_windows), default=0.0)
    graceful_win = next(((s, e) for k, s, e in restart_windows if k == "graceful"), None)
    kill9_win = next(((s, e) for k, s, e in restart_windows if k == "kill9"), None)
    last_restart_ready = max((end for _, _, end in restart_windows), default=0.0)

    for spec in specs:
        runs = _read_history_runs(spec.sched_root, spec.job_id)
        tag_deliveries = deliveries_by_tag.get(spec.tag, [])
        unique_deliveries = [d for d in tag_deliveries if not d.duplicated_uuid]

        total_actual_runs += len(runs)
        total_deliveries_raw += len(tag_deliveries)
        total_deliveries_unique += len(unique_deliveries)

        # 1. 同轮重复运行核对
        seen_sched: dict[int, int] = {}
        for r in runs:
            key = round(float(r.get("scheduled_for") or 0.0))
            seen_sched[key] = seen_sched.get(key, 0) + 1
        dup_runs = sum(max(0, cnt - 1) for cnt in seen_sched.values())
        total_duplicate_runs += dup_runs
        if dup_runs:
            per_monitor_issues.append(f"{spec.tag}: duplicate_runs={dup_runs}")

        # 2. 重复送达核对（同一监控送达数超过运行数，或非幂等重发）
        dup_deliv = max(0, len(unique_deliveries) - len(runs))
        total_duplicate_deliveries += dup_deliv
        if dup_deliv:
            per_monitor_issues.append(
                f"{spec.tag}: unique_deliveries={len(unique_deliveries)} > runs={len(runs)}"
            )

        # 3. 应到轮次 vs 实际轮次
        expected_slots = _expected_due_slots(spec, window_end)
        expected_count = len(expected_slots)
        total_expected += expected_count
        missed = max(0, expected_count - len(runs))
        total_missed += missed
        if missed:
            per_monitor_issues.append(f"{spec.tag}: expected>={expected_count}, got runs={len(runs)}")
        if len(unique_deliveries) < len(runs):
            per_monitor_issues.append(
                f"{spec.tag}: runs={len(runs)} but unique_deliveries={len(unique_deliveries)}"
            )

        # 4. 相邻两轮间隔统计（平时 / 重启前 / 重启间 / 跨正常重启 / 跨 kill-9 / 重启后）
        actual_times = [_run_actual_ts(r) for r in runs]
        for i in range(1, len(actual_times)):
            prev_t, curr_t = actual_times[i - 1], actual_times[i]
            gap = curr_t - prev_t
            # 跳过改 120s 监控改后的正常 120s 间隔，避免污染 60s 监控的最大间隔指标
            if spec.role == "update_120" and spec.updated_at_wall > 0 and curr_t >= spec.updated_at_wall:
                continue
            straddled = ""
            for kind, r_start, r_end in restart_windows:
                if prev_t <= r_end and curr_t >= r_start:
                    straddled = kind
                    break
            if straddled == "graceful":
                max_gap_across_graceful = max(max_gap_across_graceful, gap)
            elif straddled == "kill9":
                max_gap_across_kill9 = max(max_gap_across_kill9, gap)
            else:
                max_gap_normal = max(max_gap_normal, gap)
                if first_restart_start > 0 and curr_t <= first_restart_start:
                    max_gap_before_restart = max(max_gap_before_restart, gap)
                if graceful_win is not None and kill9_win is not None:
                    if prev_t >= graceful_win[1] and curr_t <= kill9_win[0]:
                        max_gap_between_restarts = max(max_gap_between_restarts, gap)
                if last_restart_ready > 0 and prev_t >= last_restart_ready:
                    max_gap_after_restart = max(max_gap_after_restart, gap)

        # 5. 特殊角色核对
        if spec.role == "pause" and spec.paused_at_wall > 0:
            late_runs = [r for r in runs if float(r.get("scheduled_for") or 0.0) > spec.paused_at_wall + 2.0]
            late_delivs = [d for d in unique_deliveries if d.received_at > spec.paused_at_wall + 10.0]
            special_summary["pause"] = {
                "runs": len(runs),
                "delivs": len(unique_deliveries),
                "late_runs": len(late_runs),
                "late_delivs": len(late_delivs),
            }
            if late_runs or late_delivs:
                pause_violations.append(
                    f"{spec.tag}: fired after pause (late_runs={len(late_runs)}, late_delivs={len(late_delivs)})"
                )

        if spec.role == "update_120" and spec.updated_at_wall > 0:
            post_scheds = [
                float(r.get("scheduled_for") or 0.0)
                for r in runs
                if float(r.get("scheduled_for") or 0.0) >= spec.updated_at_wall + 10.0
            ]
            post_gaps = [round(post_scheds[i] - post_scheds[i - 1], 1) for i in range(1, len(post_scheds))]
            special_summary["update_120"] = {
                "runs": len(runs),
                "delivs": len(unique_deliveries),
                "post_runs": len(post_scheds),
                "post_gaps": post_gaps,
            }
            if len(post_scheds) >= 2 and any(abs(g - 120.0) > 2.0 for g in post_gaps):
                update_violations.append(f"{spec.tag}: post-update gaps={post_gaps} != 120s")

        if spec.role == "timeout":
            missing_deadline = [r for r in runs if not r.get("run_deadline_at")]
            special_summary["timeout"] = {
                "runs": len(runs),
                "delivs": len(unique_deliveries),
                "missing_deadline": len(missing_deadline),
            }
            if missing_deadline:
                timeout_violations.append(f"{spec.tag}: {len(missing_deadline)} runs missing run_deadline_at")

        if spec.role == "created_mid":
            special_summary["created_mid"] = {
                "expected": expected_count,
                "runs": len(runs),
                "delivs": len(unique_deliveries),
            }
            if expected_count > 0 and not runs:
                create_violations.append(f"{spec.tag}: newly created monitor never ran")

    return {
        "elapsed_seconds": round(elapsed_seconds, 2),
        "monitor_count": len(specs),
        "expected_rounds": total_expected,
        "actual_runs": total_actual_runs,
        "unique_deliveries": total_deliveries_unique,
        "raw_deliveries": total_deliveries_raw,
        "missed_rounds": total_missed,
        "duplicate_runs": total_duplicate_runs,
        "duplicate_deliveries": total_duplicate_deliveries,
        "max_gap_normal_s": round(max_gap_normal, 2),
        "max_gap_before_restart_s": round(max_gap_before_restart, 2),
        "max_gap_between_restarts_s": round(max_gap_between_restarts, 2),
        "max_gap_across_graceful_s": round(max_gap_across_graceful, 2),
        "max_gap_across_kill9_s": round(max_gap_across_kill9, 2),
        "max_gap_after_restart_s": round(max_gap_after_restart, 2),
        "chatter": chatter_stats,
        "special": special_summary,
        "pause_violations": pause_violations,
        "update_violations": update_violations,
        "timeout_violations": timeout_violations,
        "create_violations": create_violations,
        "per_monitor_issues": per_monitor_issues[:20],
        "per_monitor_issue_count": len(per_monitor_issues),
    }


def run_monitor_soak(tmp_path: Path, cfg: SoakConfig) -> dict[str, Any]:
    """执行一次完整的监控长稳与重启演练，返回结构化指标字典。"""
    with memory_disk_dir(tmp_path, prefix=f"g205_{cfg.label}_") as run_dir:
        mock_llm = G205MockLLMServer()
        fake_feishu = G205FakeFeishuServer()
        mock_llm.start()
        fake_feishu.start()
        gw = G205GatewayProcess(run_dir, mock_llm, fake_feishu)
        chatter_stop = threading.Event()
        chatter_stats = {"sent": 0, "ok": 0, "during_restart": 0, "failed": 0}
        chatter_lock = threading.Lock()
        restarting_flag = threading.Event()
        restart_windows: list[tuple[str, float, float]] = []

        def _chatter_loop() -> None:
            seq = 0
            while not chatter_stop.is_set():
                if not restarting_flag.is_set():
                    for c_idx in range(1, cfg.chatter_user_count + 1):
                        if chatter_stop.is_set() or restarting_flag.is_set():
                            break
                        seq += 1
                        uid = f"ou_g205_chat{c_idx:02d}"
                        cid = f"oc_g205_chat{c_idx:02d}"
                        status, body = gw.ask_feishu(uid, cid, f"G205_CHAT_PING:{uid}_{seq}", timeout=20.0)
                        with chatter_lock:
                            chatter_stats["sent"] += 1
                            if status == 200 and body.get("ok") is True:
                                chatter_stats["ok"] += 1
                            elif restarting_flag.is_set() or status == 503:
                                chatter_stats["during_restart"] += 1
                            else:
                                chatter_stats["failed"] += 1
                chatter_stop.wait(cfg.chatter_interval_seconds)

        chatter_thread = threading.Thread(target=_chatter_loop, name="g205-chatter", daemon=True)
        try:
            _seed_shared_model_profile(gw.workspace, gw.agent_home, mock_llm.api_base)
            t0_mono = time.monotonic()
            t0_wall = time.time()
            specs = _seed_feishu_monitors(gw.workspace, gw.agent_home, cfg, t0_wall)

            gw.start(timeout=90.0)
            chatter_thread.start()

            did_update = False
            did_pause = False
            did_graceful = False
            did_create = False
            did_kill9 = cfg.kill9_restart_at_seconds is None

            update_spec = next(s for s in specs if s.role == "update_120")
            pause_spec = next(s for s in specs if s.role == "pause")
            creator_spec = specs[-1]

            end_mono = t0_mono + cfg.duration_seconds
            while time.monotonic() < end_mono:
                elapsed = time.monotonic() - t0_mono

                if not did_update and elapsed >= cfg.update_at_seconds:
                    did_update = True
                    st, body = gw.ask_feishu(
                        update_spec.user_id,
                        update_spec.chat_id,
                        f"G205_CMD_UPDATE_120:{update_spec.job_id}",
                        timeout=45.0,
                    )
                    assert st == 200 and body.get("ok") is True, f"update_120 failed: {st} {body}"
                    update_spec.updated_at_wall = time.time()
                    update_spec.every_seconds = 120

                if not did_pause and elapsed >= cfg.pause_at_seconds:
                    did_pause = True
                    st, body = gw.ask_feishu(
                        pause_spec.user_id,
                        pause_spec.chat_id,
                        f"G205_CMD_PAUSE:{pause_spec.job_id}",
                        timeout=45.0,
                    )
                    assert st == 200 and body.get("ok") is True, f"pause failed: {st} {body}"
                    pause_spec.paused_at_wall = time.time()

                if not did_graceful and elapsed >= cfg.graceful_restart_at_seconds:
                    did_graceful = True
                    restarting_flag.set()
                    r_start = time.time()
                    gw.stop_gracefully(timeout=30.0)
                    r_ready = gw.start(timeout=90.0)
                    restarting_flag.clear()
                    restart_windows.append(("graceful", r_start, r_ready))

                if not did_create and elapsed >= cfg.create_at_seconds:
                    did_create = True
                    new_tag = "DYN_NEW"
                    st, body = gw.ask_feishu(
                        creator_spec.user_id,
                        creator_spec.chat_id,
                        f"G205_CMD_CREATE:{new_tag}",
                        timeout=45.0,
                    )
                    assert st == 200 and body.get("ok") is True, f"create_mid failed: {st} {body}"
                    new_job_id = mock_llm.created_job_ids.get(new_tag, "")
                    assert new_job_id, (
                        f"created job_id not captured for {new_tag}: "
                        f"tool_out={mock_llm.cmd_tool_outputs.get(f'create:{new_tag}', '')!r} "
                        f"reply={body.get('response') or body.get('output')!r}"
                    )
                    now_wall = time.time()
                    specs.append(
                        MonitorSpec(
                            tag=new_tag,
                            user_id=creator_spec.user_id,
                            chat_id=creator_spec.chat_id,
                            owner_home=creator_spec.owner_home,
                            sched_root=creator_spec.sched_root,
                            job_id=new_job_id,
                            anchor_at=now_wall,
                            every_seconds=60,
                            role="created_mid",
                            created_at_wall=now_wall,
                        )
                    )

                if not did_kill9 and cfg.kill9_restart_at_seconds is not None and elapsed >= cfg.kill9_restart_at_seconds:
                    did_kill9 = True
                    restarting_flag.set()
                    r_start = time.time()
                    gw.kill_9()
                    r_ready = gw.start(timeout=90.0)
                    restarting_flag.clear()
                    restart_windows.append(("kill9", r_start, r_ready))

                time.sleep(0.5)

            chatter_stop.set()
            chatter_thread.join(timeout=15.0)
            window_end = time.time()
            gw.stop_gracefully(timeout=30.0)
            total_elapsed = time.monotonic() - t0_mono
            report = _evaluate_soak(
                specs,
                fake_feishu.snapshot_deliveries(),
                restart_windows,
                window_end,
                dict(chatter_stats),
                total_elapsed,
            )
            print(f"[G205_METRICS:{cfg.label}] {json.dumps(report, ensure_ascii=False)}")
            return report
        finally:
            chatter_stop.set()
            if chatter_thread.is_alive():
                chatter_thread.join(timeout=5.0)
            gw.stop_gracefully(timeout=20.0)
            fake_feishu.close()
            mock_llm.close()
