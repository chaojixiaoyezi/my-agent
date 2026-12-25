"""G185 功能一致对照测试共享夹具：真实 Gateway 子进程 + 本地回环剧本假模型 + 归一化对比器。

只服务 test_fc_g185_*.py，不修改产品代码，不切回旧文件布局。
"""

from __future__ import annotations

import contextlib
import json
import os
import re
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

import agent_py_agent
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.tests.support.ci_authenticated_gateway import authenticated_headers

TERMINAL_STATUSES = frozenset({"done", "failed", "cancelled", "interrupted", "work_pending"})

_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)
_REQ_ID_RE = re.compile(r"\breq_[a-zA-Z0-9_-]+\b")
_RUN_ID_RE = re.compile(r"\b(?:run|sub|job|art|tsk|call|msg|turn)_[a-zA-Z0-9_-]+\b")
_ISO_TS_RE = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?")
_LOCAL_PORT_RE = re.compile(r"127\.0\.0\.1:\d+")
_DURATION_MS_RE = re.compile(r"duration_ms=\d+")
_VOLATILE_KEYS = frozenset(
    {
        "request_id",
        "id",
        "run_id",
        "subagent_run_id",
        "task_id",
        "operation_id",
        "attempt_id",
        "turn_id",
        "message_id",
        "trace_id",
        "created_at",
        "updated_at",
        "started_at",
        "ended_at",
        "completed_at",
        "timestamp",
        "ts",
        "elapsed_ms",
        "duration_ms",
        "latency_ms",
        "pid",
        "port",
        "next_run_at",
        "last_run_at",
        "trigger_time",
    }
)


@dataclass(frozen=True)
class G185User:
    name: str
    user_id: str
    channel: str
    conversation_id: str
    owner: OwnerIdentity


def local_main_user(conv_id: str = "g185-conv-main") -> G185User:
    return G185User(
        name="main",
        user_id="local-agent",
        channel="chat",
        conversation_id=conv_id,
        owner=OwnerIdentity.local_main(),
    )


def feishu_user(owner_id: str, conv_id: str) -> G185User:
    return G185User(
        name=owner_id,
        user_id=owner_id,
        channel="feishu",
        conversation_id=conv_id,
        owner=OwnerIdentity(provider="feishu", owner_kind="user", owner_id=owner_id),
    )


def text_reply(content: str, *, prompt_tokens: int = 20, completion_tokens: int = 10) -> dict[str, Any]:
    return {
        "kind": "text",
        "content": content,
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }


def tool_calls_reply(
    calls: list[tuple[str, dict[str, Any]]],
    *,
    content: str = "",
    prompt_tokens: int = 25,
    completion_tokens: int = 15,
) -> dict[str, Any]:
    formatted = []
    for idx, (name, args) in enumerate(calls):
        formatted.append(
            {
                "id": f"call_g185_{idx}_{uuid.uuid4().hex[:8]}",
                "type": "function",
                "function": {
                    "name": name,
                    "arguments": json.dumps(args, ensure_ascii=False),
                },
            }
        )
    return {
        "kind": "tool_calls",
        "content": content,
        "tool_calls": formatted,
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }


class ScriptedMockLLMServer:
    """本地回环 OpenAI 兼容假模型：按剧本回话或发工具调用，并完整记录模型收到的请求体。"""

    def __init__(self, handler: Callable[[dict[str, Any], int], dict[str, Any]] | None = None) -> None:
        self._lock = threading.Lock()
        self._queue: list[dict[str, Any]] = []
        self._handler = handler
        self.recorded_requests: list[dict[str, Any]] = []
        self.probe_requests: list[dict[str, Any]] = []
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def api_base(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{self._server.server_port}/v1"

    def set_handler(self, handler: Callable[[dict[str, Any], int], dict[str, Any]] | None) -> None:
        with self._lock:
            self._handler = handler

    def enqueue(self, *replies: dict[str, Any]) -> None:
        with self._lock:
            self._queue.extend(replies)

    def clear_recorded(self) -> None:
        with self._lock:
            self.recorded_requests.clear()

    def _next_reply(self, payload: dict[str, Any], call_index: int) -> dict[str, Any]:
        with self._lock:
            handler = self._handler
            if handler is None and self._queue:
                return self._queue.pop(0)
        if handler is not None:
            return handler(payload, call_index)
        return text_reply(f"G185_DEFAULT_REPLY_{call_index}")

    def start(self) -> None:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                payload = json.loads(raw.decode("utf-8"))
                messages = payload.get("messages") or []
                probe_nonce = None
                for msg in reversed(messages):
                    if isinstance(msg, dict) and msg.get("role") == "user":
                        m_probe = re.search(
                            r"my_agent_capability_probe.*?nonce\s+([a-zA-Z0-9_-]+)",
                            str(msg.get("content") or ""),
                        )
                        if m_probe:
                            probe_nonce = m_probe.group(1)
                        break

                if probe_nonce is not None:
                    with outer._lock:
                        call_index = len(outer.probe_requests)
                        outer.probe_requests.append({"nonce": probe_nonce, "path": self.path})
                    spec = tool_calls_reply([("my_agent_capability_probe", {"nonce": probe_nonce})])
                else:
                    with outer._lock:
                        call_index = len(outer.recorded_requests)
                        tools_raw = payload.get("tools") or []
                        tool_names = [
                            str((t.get("function") or {}).get("name") or "")
                            for t in tools_raw
                            if isinstance(t, dict)
                        ]
                        outer.recorded_requests.append(
                            {
                                "call_index": call_index,
                                "path": self.path,
                                "model": payload.get("model"),
                                "stream": bool(payload.get("stream")),
                                "tool_names": tool_names,
                                "messages": messages,
                            }
                        )
                    spec = outer._next_reply(payload, call_index)
                usage = spec.get("usage") or {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30}
                msg_id = f"chatcmpl-g185-{call_index}"
                is_tool = spec.get("kind") == "tool_calls"

                if payload.get("stream"):
                    chunks: list[dict[str, Any]] = []
                    if is_tool:
                        if spec.get("content"):
                            chunks.append(
                                {
                                    "id": msg_id,
                                    "object": "chat.completion.chunk",
                                    "choices": [
                                        {
                                            "index": 0,
                                            "delta": {"role": "assistant", "content": spec["content"]},
                                            "finish_reason": None,
                                        }
                                    ],
                                }
                            )
                        delta_tcs = []
                        for idx, tc in enumerate(spec.get("tool_calls") or []):
                            delta_tcs.append(
                                {
                                    "index": idx,
                                    "id": tc["id"],
                                    "type": "function",
                                    "function": {
                                        "name": tc["function"]["name"],
                                        "arguments": tc["function"]["arguments"],
                                    },
                                }
                            )
                        chunks.append(
                            {
                                "id": msg_id,
                                "object": "chat.completion.chunk",
                                "choices": [
                                    {
                                        "index": 0,
                                        "delta": {"role": "assistant", "tool_calls": delta_tcs},
                                        "finish_reason": None,
                                    }
                                ],
                            }
                        )
                        chunks.append(
                            {
                                "id": msg_id,
                                "object": "chat.completion.chunk",
                                "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                                "usage": usage,
                            }
                        )
                    else:
                        chunks.append(
                            {
                                "id": msg_id,
                                "object": "chat.completion.chunk",
                                "choices": [
                                    {
                                        "index": 0,
                                        "delta": {"role": "assistant", "content": str(spec.get("content") or "")},
                                        "finish_reason": None,
                                    }
                                ],
                            }
                        )
                        chunks.append(
                            {
                                "id": msg_id,
                                "object": "chat.completion.chunk",
                                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                                "usage": usage,
                            }
                        )
                    body = (
                        "".join(f"data: {json.dumps(c, ensure_ascii=False)}\n\n" for c in chunks)
                        + "data: [DONE]\n\n"
                    ).encode("utf-8")
                    mime = "text/event-stream"
                else:
                    if is_tool:
                        message: dict[str, Any] = {
                            "role": "assistant",
                            "content": spec.get("content") or None,
                            "tool_calls": spec.get("tool_calls") or [],
                        }
                        finish_reason = "tool_calls"
                    else:
                        message = {"role": "assistant", "content": str(spec.get("content") or "")}
                        finish_reason = "stop"
                    body = json.dumps(
                        {
                            "id": msg_id,
                            "object": "chat.completion",
                            "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
                            "usage": usage,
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


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_until(predicate: Callable[[], Any], *, timeout: float = 45.0, interval: float = 0.05, desc: str = "condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        val = predicate()
        if val:
            return val
        time.sleep(interval)
    raise AssertionError(f"等待 {timeout}s 后未满足条件：{desc}")


def _yaml_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return json.dumps(value, ensure_ascii=False)


def _render_yaml_dict(mapping: dict[str, Any], indent: int = 0) -> list[str]:
    lines: list[str] = []
    prefix = " " * indent
    for key, val in mapping.items():
        if isinstance(val, dict):
            if not val:
                lines.append(f"{prefix}{key}: {{}}")
            else:
                lines.append(f"{prefix}{key}:")
                lines.extend(_render_yaml_dict(val, indent + 2))
        elif isinstance(val, list):
            lines.append(f"{prefix}{key}: {json.dumps(val, ensure_ascii=False)}")
        else:
            lines.append(f"{prefix}{key}: {_yaml_scalar(val)}")
    return lines


@dataclass
class G185GatewayHarness:
    tmp_path: Path
    mock_llm: ScriptedMockLLMServer
    users: tuple[G185User, ...]
    code_root: Path | None = None
    extra_config: dict[str, Any] = field(default_factory=dict)
    extra_env: dict[str, str] = field(default_factory=dict)
    port: int = field(default_factory=_free_port)
    process: subprocess.Popen | None = None
    _log_handle: Any = None
    run_index: int = 0

    @property
    def agent_home(self) -> Path:
        return self.tmp_path / "agent_home"

    @property
    def home_dir(self) -> Path:
        return self.tmp_path / "proc_home"

    @property
    def workspace_dir(self) -> Path:
        return self.tmp_path / "workspace"

    @property
    def config_path(self) -> Path:
        return self.tmp_path / "agent.yaml"

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def current_log_path(self) -> Path:
        return self.tmp_path / f"gateway_run_{self.run_index}.log"

    def owner_home_dir(self, user: G185User) -> Path:
        return resolve_owner_home(self.agent_home, user.owner).home_dir

    def prepare_config(self) -> None:
        self.agent_home.mkdir(parents=True, exist_ok=True)
        self.home_dir.mkdir(parents=True, exist_ok=True)
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        cfg: dict[str, Any] = {
            "gateway_port": self.port,
            "gateway_bind_host": "127.0.0.1",
            "my_agent_home": str(self.agent_home),
            "model_backend": "openai_compatible",
            "model_name": "g185-mock-model",
            "api_base": self.mock_llm.api_base,
            "api_key": "g185-test-key",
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
            "gateway_max_workers": 6,
        }
        cfg.update(self.extra_config)
        self.config_path.write_text("\n".join(_render_yaml_dict(cfg)) + "\n", encoding="utf-8")

    def start(self) -> None:
        self.prepare_config()
        self.run_index += 1
        repo_root = (
            str(self.code_root.resolve())
            if self.code_root is not None
            else str(Path(agent_py_agent.__file__).resolve().parents[1])
        )
        py_paths = [repo_root]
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
        env.update(self.extra_env)

        self._log_handle = self.current_log_path.open("wb")
        gil = ("-X", "gil=0") if getattr(sys, "_is_gil_enabled", lambda: True)() is False else ()
        cmd = [sys.executable, *gil, "-m", "agent_py_agent", "--config", str(self.config_path), "gateway", "run"]
        self.process = subprocess.Popen(
            cmd,
            cwd=self.workspace_dir,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=self._log_handle,
            stderr=subprocess.STDOUT,
            close_fds=True,
            start_new_session=True,
        )
        self._wait_ready()
        if self.run_index == 1:
            self.configure_models_for_users()

    def restart(self) -> None:
        self.stop_gracefully()
        self.start()

    def get_status(self, *, timeout: float = 5.0) -> dict[str, Any]:
        with urllib.request.urlopen(f"{self.base_url}/status", timeout=timeout) as resp:
            assert resp.status == 200, f"/status HTTP {resp.status}"
            return json.loads(resp.read().decode("utf-8"))

    def _wait_ready(self, *, timeout: float = 120.0) -> None:
        assert self.process is not None
        pid = self.process.pid
        last_seen: list[Any] = [None]

        def _check():
            assert self.process is not None
            if self.process.poll() is not None:
                tail = (
                    self.current_log_path.read_text(encoding="utf-8", errors="replace")[-3000:]
                    if self.current_log_path.exists()
                    else ""
                )
                raise AssertionError(
                    f"Gateway 子进程提前退出 (code={self.process.returncode})\n--- log tail ---\n{tail}"
                )
            try:
                data = self.get_status(timeout=1.0)
                last_seen[0] = data
                if data.get("status") == "running" and data.get("pid") == pid:
                    return data
            except OSError as exc:
                last_seen[0] = repr(exc)
                return None
            return None

        try:
            wait_until(_check, timeout=timeout, interval=0.05, desc=f"gateway pid={pid} /status running")
        except AssertionError as exc:
            tail = (
                self.current_log_path.read_text(encoding="utf-8", errors="replace")[-3000:]
                if self.current_log_path.exists()
                else ""
            )
            raise AssertionError(f"{exc} (last={last_seen[0]!r})\n--- log tail ---\n{tail}") from exc

    def stop_gracefully(self) -> None:
        if self.process is not None:
            pid = self.process.pid
            if self.process.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    self.process.send_signal(signal.SIGTERM)
                try:
                    self.process.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(pid, signal.SIGKILL)
                    self.process.wait(timeout=30)
            self.process = None
        if self._log_handle is not None:
            self._log_handle.close()
            self._log_handle = None

    def _headers(self, user: G185User) -> dict[str, str]:
        headers = authenticated_headers(self.agent_home, user=user.user_id, channel=user.channel)
        headers["Content-Type"] = "application/json"
        return headers

    def http_json(
        self,
        method: str,
        path: str,
        user: G185User,
        body: dict[str, Any] | None = None,
        *,
        timeout: float = 45.0,
    ) -> tuple[int, dict[str, Any]]:
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(f"{self.base_url}{path}", data=data, headers=self._headers(user), method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return resp.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace") if exc.fp is not None else ""
            try:
                parsed = json.loads(raw) if raw else {}
            except ValueError:
                parsed = {"raw": raw}
            return exc.code, parsed

    def configure_models_for_users(self) -> None:
        for user in self.users:
            profile_id = str(uuid.uuid4())
            s1, b1 = 0, {}
            for _ in range(5):
                s1, b1 = self.http_json(
                    "POST",
                    "/client/models",
                    user,
                    {
                        "operation": "add",
                        "conversation_id": user.conversation_id,
                        "profile_id": profile_id,
                        "profile": {
                            "model_backend": "openai_compatible",
                            "model_name": "g185-mock-model",
                            "api_base": self.mock_llm.api_base,
                            "api_key": "g185-test-key",
                            "model_context_window_tokens": 96000,
                        },
                    },
                )
                if not (s1 == 503 and b1.get("error_code") == "MODEL_METADATA_BUSY"):
                    break
                time.sleep(0.25)
            assert s1 == 200 and b1.get("ok") is True, f"add model failed: {s1} {b1}"
            s2, b2 = self.http_json("POST", "/client/models", user, {"operation": "set_default", "profile_id": profile_id})
            assert s2 == 200 and b2.get("ok") is True, f"set_default failed: {s2} {b2}"
            s3, b3 = self.http_json(
                "POST",
                "/client/models",
                user,
                {"operation": "select", "conversation_id": user.conversation_id, "profile_id": profile_id},
            )
            assert s3 == 200 and b3.get("ok") is True, f"select failed: {s3} {b3}"

    def ask_submit(
        self,
        user: G185User,
        goal: str,
        *,
        conversation_id: str | None = None,
        workspace_cwd: Path | None = None,
        extra_payload: dict[str, Any] | None = None,
        timeout: float = 45.0,
    ) -> tuple[int, dict[str, Any]]:
        payload: dict[str, Any] = {
            "goal": goal,
            "conversation_id": conversation_id or user.conversation_id,
            "metadata": {"message_id": f"msg-g185-{uuid.uuid4().hex[:8]}"},
        }
        if user.channel == "chat":
            cwd = str(workspace_cwd or self.workspace_dir)
            payload["workspace"] = {"cwd": cwd, "roots": [cwd]}
        if extra_payload:
            payload.update(extra_payload)
        return self.http_json("POST", "/ask", user, payload, timeout=timeout)

    def poll_result(
        self,
        request_id: str,
        user: G185User,
        *,
        timeout: float = 120.0,
    ) -> tuple[int, dict[str, Any]]:
        deadline = time.monotonic() + timeout
        last_status = 0
        last_body: dict[str, Any] = {}
        while time.monotonic() < deadline:
            p_status, p_body = self.http_json("GET", f"/result/{request_id}", user, timeout=20.0)
            last_status, last_body = p_status, p_body
            if p_status == 200 and str(p_body.get("status") or "") in TERMINAL_STATUSES:
                return p_status, p_body
            if p_status >= 400 and p_status != 404:
                return p_status, p_body
            time.sleep(0.08)
        raise AssertionError(f"request_id={request_id} 未在 {timeout}s 内完成: HTTP {last_status} {last_body}")

    def ask(
        self,
        user: G185User,
        goal: str,
        *,
        conversation_id: str | None = None,
        workspace_cwd: Path | None = None,
        extra_payload: dict[str, Any] | None = None,
        timeout: float = 120.0,
    ) -> tuple[int, dict[str, Any]]:
        status, reply = self.ask_submit(
            user,
            goal,
            conversation_id=conversation_id,
            workspace_cwd=workspace_cwd,
            extra_payload=extra_payload,
            timeout=min(timeout, 45.0),
        )
        if status not in (200, 202):
            return status, reply
        request_id = str(reply.get("request_id") or "").strip()
        if not request_id:
            return status, reply
        return self.poll_result(request_id, user, timeout=timeout)


def normalize_text(text: str, replacements: list[tuple[str, str]] = ()) -> str:
    out = text
    for src, dst in replacements:
        if src:
            out = out.replace(src, dst)
    out = _LOCAL_PORT_RE.sub("127.0.0.1:<PORT>", out)
    out = _UUID_RE.sub("<UUID>", out)
    out = _REQ_ID_RE.sub("<REQ_ID>", out)
    out = _RUN_ID_RE.sub("<ID>", out)
    out = _ISO_TS_RE.sub("<ISO_TS>", out)
    out = _DURATION_MS_RE.sub("duration_ms=<MS>", out)
    return out


def extract_reply_text(body: dict[str, Any]) -> str:
    cd = body.get("channel_delivery")
    if isinstance(cd, dict) and cd.get("content"):
        return str(cd["content"])
    for k in ("output", "result", "response", "text"):
        if body.get(k):
            return str(body[k])
    return ""


def messages_since_tag(payload: dict[str, Any], tag: str) -> list[dict[str, Any]]:
    msgs = [m for m in (payload.get("messages") or []) if isinstance(m, dict)]
    for idx in range(len(msgs) - 1, -1, -1):
        if tag in str(msgs[idx].get("content") or ""):
            return msgs[idx:]
    return []


def tool_count_since_tag(payload: dict[str, Any], tag: str) -> int:
    return sum(1 for msg in messages_since_tag(payload, tag) if msg.get("role") == "tool")


def tool_messages_since_tag(recorded_requests: list[dict[str, Any]], tag: str) -> list[str]:
    if not recorded_requests:
        return []
    return [
        str(msg.get("content") or "")
        for msg in messages_since_tag(recorded_requests[-1], tag)
        if msg.get("role") == "tool"
    ]


def all_tool_messages(recorded_requests: list[dict[str, Any]]) -> list[str]:
    if not recorded_requests:
        return []
    return [
        str(msg.get("content") or "")
        for msg in (recorded_requests[-1].get("messages") or [])
        if isinstance(msg, dict) and msg.get("role") == "tool"
    ]


def normalize_for_compare(obj: Any, *, replacements: list[tuple[str, str]] = ()) -> Any:
    if isinstance(obj, str):
        return normalize_text(obj, replacements)
    if isinstance(obj, list):
        return [normalize_for_compare(item, replacements=replacements) for item in obj]
    if isinstance(obj, dict):
        result: dict[str, Any] = {}
        for k, v in obj.items():
            if k in _VOLATILE_KEYS:
                result[k] = "<VOLATILE>"
            else:
                result[k] = normalize_for_compare(v, replacements=replacements)
        return result
    return obj


def diff_objects(old_obj: Any, new_obj: Any, path: str = "$", *, max_diffs: int = 20) -> list[str]:
    diffs: list[str] = []

    def _walk(a: Any, b: Any, cur: str) -> None:
        if len(diffs) >= max_diffs:
            return
        if type(a) is not type(b):
            diffs.append(f"{cur}: type old={type(a).__name__}({a!r:.80}) != new={type(b).__name__}({b!r:.80})")
            return
        if isinstance(a, dict):
            ak, bk = set(a.keys()), set(b.keys())
            for k in sorted(ak - bk):
                diffs.append(f"{cur}.{k}: only in old ({a[k]!r:.80})")
            for k in sorted(bk - ak):
                diffs.append(f"{cur}.{k}: only in new ({b[k]!r:.80})")
            for k in sorted(ak & bk):
                _walk(a[k], b[k], f"{cur}.{k}")
            return
        if isinstance(a, list):
            if len(a) != len(b):
                diffs.append(f"{cur}: len old={len(a)} != new={len(b)}")
            for idx in range(min(len(a), len(b))):
                _walk(a[idx], b[idx], f"{cur}[{idx}]")
            return
        if a != b:
            diffs.append(f"{cur}: old={a!r:.100} != new={b!r:.100}")

    _walk(old_obj, new_obj, path)
    return diffs
