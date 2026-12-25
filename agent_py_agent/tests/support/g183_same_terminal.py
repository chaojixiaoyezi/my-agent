"""G183 终端 24 件事线上版 vs 新版对照测试夹具（真实 Gateway 子进程 + 回环假模型）。

只服务 test_fc_g183_*.py 与 mailbox/work/my-agent/fc/g183/ 对照脚本，不修改产品代码。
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
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import agent_py_agent
from agent_py_agent.tests.support.ci_authenticated_gateway import authenticated_headers

LOCAL_USER_ID = "local-agent"
LOCAL_CHANNEL = "chat"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_until(
    predicate: Callable[[], Any],
    *,
    timeout: float = 45.0,
    interval: float = 0.05,
    desc: str = "condition",
) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        val = predicate()
        if val:
            return val
        time.sleep(interval)
    raise AssertionError(f"等待 {timeout}s 后未满足条件：{desc}")


def _extract_last_user_text(messages: list[dict[str, Any]]) -> str:
    for msg in reversed(messages):
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = []
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    parts.append(str(block.get("text") or ""))
            if parts:
                return "\n".join(parts)
    return ""


_PROBE_RE = re.compile(
    r"Call\s+(my_agent_capability_probe|my_agent_unlisted_probe_[0-9a-f]+)\s+exactly\s+once\s+with\s+nonce\s+([0-9a-f]+)"
)
_PROBE_ARGS_RE = re.compile(r"Pass these exact arguments:\s*(\{.*\})\.\s*Do not answer in prose\.")


def _detect_capability_probe(payload: dict[str, Any]) -> dict[str, Any] | None:
    messages = payload.get("messages") or []
    last_user = _extract_last_user_text(messages)
    m = _PROBE_RE.search(last_user)
    if not m:
        return None
    tool_name = m.group(1)
    nonce = m.group(2)
    args_str = json.dumps({"nonce": nonce}, ensure_ascii=False)
    m_args = _PROBE_ARGS_RE.search(last_user)
    if m_args:
        args_str = m_args.group(1)
    return {
        "tool_calls": [
            {
                "id": f"call_probe_{nonce[:8]}",
                "name": tool_name,
                "arguments": args_str,
            }
        ]
    }


class G183MockLLMServer:
    """本地回环 OpenAI 兼容假模型：记录完整请求体并支持可编程回复/流式/工具调用/报错。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.requests: list[dict[str, Any]] = []
        self._entered = threading.Condition(self._lock)
        self._stop_event = threading.Event()
        self._handler: Callable[[dict[str, Any], int], dict[str, Any] | None] | None = None
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        assert self._server is not None
        return int(self._server.server_port)

    @property
    def api_base(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def set_handler(self, handler: Callable[[dict[str, Any], int], dict[str, Any] | None] | None) -> None:
        with self._lock:
            self._handler = handler

    def snapshot_requests(self) -> list[dict[str, Any]]:
        with self._lock:
            return [json.loads(json.dumps(item, ensure_ascii=False)) for item in self.requests]

    def wait_for_request_count(
        self,
        count: int,
        *,
        timeout: float = 30.0,
        diag_fn: Callable[[], Any] | None = None,
    ) -> None:
        deadline = time.monotonic() + timeout
        with self._lock:
            while time.monotonic() < deadline:
                if len(self.requests) >= count:
                    return
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    self._entered.wait(timeout=min(0.1, remaining))
        diag = ""
        if diag_fn is not None:
            with contextlib.suppress(Exception):
                diag = f" diag={str(diag_fn())[:140]}"
        raise AssertionError(f"等待 {timeout}s 后假模型仅收到 {len(self.requests)} 次请求，期望 >= {count}{diag}")

    def start(self) -> None:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                payload = json.loads(raw.decode("utf-8"))

                probe_spec = _detect_capability_probe(payload)
                if probe_spec is not None:
                    call_index = -1
                    spec = probe_spec
                else:
                    with outer._lock:
                        call_index = len(outer.requests)
                        outer.requests.append(payload)
                        handler_fn = outer._handler
                        outer._entered.notify_all()

                    spec = {}
                    if handler_fn is not None:
                        res = handler_fn(payload, call_index)
                        if isinstance(res, dict):
                            spec = res

                wait_ev = spec.get("wait_event")
                delay = float(spec.get("delay", 0.0) or 0.0)
                if isinstance(wait_ev, threading.Event):
                    wait_ev.wait(timeout=delay if delay > 0 else 15.0)
                elif delay > 0:
                    outer._stop_event.wait(timeout=delay)

                status = int(spec.get("status", 200))
                if status != 200:
                    err_body = spec.get("error_body") or {
                        "error": {"message": f"mock error {status}", "type": "server_error"}
                    }
                    body = json.dumps(err_body, ensure_ascii=False).encode("utf-8")
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Connection", "close")
                    for k, v in (spec.get("headers") or {}).items():
                        self.send_header(str(k), str(v))
                    self.end_headers()
                    with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                        self.wfile.write(body)
                    return

                messages = payload.get("messages") or []
                last_user = _extract_last_user_text(messages)
                tool_calls = spec.get("tool_calls")
                chunks = spec.get("chunks")
                reply = spec.get("reply")
                if reply is None and not tool_calls and not chunks:
                    reply = f"MOCK_REPLY[{call_index}]: {last_user[:80]}"
                usage = spec.get("usage") or {
                    "prompt_tokens": 100,
                    "completion_tokens": 20,
                    "total_tokens": 120,
                }

                is_stream = bool(payload.get("stream"))
                if is_stream:
                    sse_items: list[dict[str, Any]] = []
                    if tool_calls:
                        for idx, tc in enumerate(tool_calls):
                            sse_items.append(
                                {
                                    "id": f"chatcmpl-g183-{call_index}",
                                    "object": "chat.completion.chunk",
                                    "choices": [
                                        {
                                            "index": 0,
                                            "delta": {
                                                "role": "assistant",
                                                "tool_calls": [
                                                    {
                                                        "index": idx,
                                                        "id": tc.get("id", f"call_g183_{call_index}_{idx}"),
                                                        "type": "function",
                                                        "function": {
                                                            "name": tc["name"],
                                                            "arguments": tc.get("arguments", "{}"),
                                                        },
                                                    }
                                                ],
                                            },
                                            "finish_reason": None,
                                        }
                                    ],
                                }
                            )
                        sse_items.append(
                            {
                                "id": f"chatcmpl-g183-{call_index}",
                                "object": "chat.completion.chunk",
                                "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                                "usage": usage,
                            }
                        )
                    else:
                        text_chunks = list(chunks) if chunks else [str(reply)]
                        for idx, part in enumerate(text_chunks):
                            delta: dict[str, Any] = {"content": part}
                            if idx == 0:
                                delta["role"] = "assistant"
                            sse_items.append(
                                {
                                    "id": f"chatcmpl-g183-{call_index}",
                                    "object": "chat.completion.chunk",
                                    "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
                                }
                            )
                        sse_items.append(
                            {
                                "id": f"chatcmpl-g183-{call_index}",
                                "object": "chat.completion.chunk",
                                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                                "usage": usage,
                            }
                        )

                    chunk_delay = float(spec.get("chunk_delay", 0.0) or 0.0)
                    if chunk_delay <= 0:
                        raw_chunks = [
                            f"data: {json.dumps(item, ensure_ascii=False)}\n\n".encode() for item in sse_items
                        ]
                        raw_chunks.append(b"data: [DONE]\n\n")
                        body = b"".join(raw_chunks)
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Cache-Control", "no-cache")
                        self.send_header("Content-Length", str(len(body)))
                        self.send_header("Connection", "close")
                        self.end_headers()
                        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                            self.wfile.write(body)
                            self.wfile.flush()
                    else:
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Cache-Control", "no-cache")
                        self.send_header("Connection", "close")
                        self.end_headers()
                        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                            for item in sse_items:
                                line = f"data: {json.dumps(item, ensure_ascii=False)}\n\n".encode()
                                self.wfile.write(line)
                                self.wfile.flush()
                                time.sleep(chunk_delay)
                            self.wfile.write(b"data: [DONE]\n\n")
                            self.wfile.flush()
                    return

                message_obj: dict[str, Any] = {"role": "assistant"}
                finish_reason = "stop"
                if tool_calls:
                    message_obj["content"] = None
                    message_obj["tool_calls"] = [
                        {
                            "id": tc.get("id", f"call_g183_{call_index}_{idx}"),
                            "type": "function",
                            "function": {
                                "name": tc["name"],
                                "arguments": tc.get("arguments", "{}"),
                            },
                        }
                        for idx, tc in enumerate(tool_calls)
                    ]
                    finish_reason = "tool_calls"
                else:
                    message_obj["content"] = "".join(chunks) if chunks else str(reply)
                body = json.dumps(
                    {
                        "id": f"chatcmpl-g183-{call_index}",
                        "object": "chat.completion",
                        "choices": [{"index": 0, "message": message_obj, "finish_reason": finish_reason}],
                        "usage": usage,
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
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


@dataclass
class G183GatewayHarness:
    tmp_path: Path
    scenario: str
    mock_llm: G183MockLLMServer
    repo_root_override: Path | None = None
    extra_config: dict[str, Any] = field(default_factory=dict)
    deployment_policy: dict[str, Any] | None = None
    port: int = field(default_factory=_free_port)
    gateway_proc: subprocess.Popen | None = None
    _gw_log: Any = None
    gw_run_index: int = 0

    @property
    def agent_home(self) -> Path:
        return self.tmp_path / "owners" / "local" / f"g183_{self.scenario}"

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

    def prepare_config(self) -> None:
        self.agent_home.mkdir(parents=True, exist_ok=True)
        self.home_dir.mkdir(parents=True, exist_ok=True)
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        if self.deployment_policy is not None:
            policy_dir = self.agent_home / "config"
            policy_dir.mkdir(parents=True, exist_ok=True)
            (policy_dir / "deployment_policy.json").write_text(
                json.dumps(self.deployment_policy, ensure_ascii=False),
                encoding="utf-8",
            )
        cfg: dict[str, Any] = {
            "gateway_port": self.port,
            "gateway_bind_host": "127.0.0.1",
            "my_agent_home": str(self.agent_home),
            "model_backend": "openai_compatible",
            "model_name": "g183-mock-model",
            "api_base": self.mock_llm.api_base,
            "api_key": "g183-test-key",
            "model_context_window_tokens": 96000,
            "enable_self_learning": False,
            "enable_plugins": False,
            "business_spaces_enabled": False,
            "enable_tools": False,
            "enable_decision_model": False,
            "home_context_enabled": False,
            "memory_curator_enabled": False,
            "gateway_per_user_owner_scoping": True,
            "gateway_user_inflight_limit": 2,
            "gateway_max_workers": 4,
            "streaming_output": True,
        }
        cfg.update(self.extra_config)
        lines = []
        for k, v in cfg.items():
            lines.append(f"{k}: {json.dumps(v, ensure_ascii=False)}")
        self.config_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _base_env(self) -> dict[str, str]:
        if self.repo_root_override is not None:
            repo_root = str(self.repo_root_override.resolve())
        else:
            repo_root = str(Path(agent_py_agent.__file__).resolve().parents[1])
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
            self._configure_local_user_model()

    def _configure_local_user_model(self) -> None:
        profile_id = "11111111-1111-4111-8111-111111111111"
        profile: dict[str, Any] = {
            "model_backend": "openai_compatible",
            "model_name": "g183-mock-model",
            "api_base": self.mock_llm.api_base,
            "api_key": "g183-test-key",
            "model_context_window_tokens": int(self.extra_config.get("model_context_window_tokens", 96000)),
        }
        if "model_input_modalities" in self.extra_config:
            profile["model_input_modalities"] = list(self.extra_config["model_input_modalities"])
        st1, b1 = self.models(
            operation="add",
            conv_id="conv-bootstrap",
            profile_id=profile_id,
            profile=profile,
        )
        assert st1 == 200 and b1.get("ok") is True, f"初始化模型配置 add 失败: {st1} {b1}"
        st2, b2 = self.models(
            operation="set_default",
            conv_id="conv-bootstrap",
            profile_id=profile_id,
        )
        assert st2 == 200 and b2.get("ok") is True, f"初始化模型配置 set_default 失败: {st2} {b2}"

    def _wait_gateway_ready(self, *, timeout: float = 90.0) -> None:
        assert self.gateway_proc is not None
        pid = self.gateway_proc.pid

        def _check():
            assert self.gateway_proc is not None
            if self.gateway_proc.poll() is not None:
                log_path = self.tmp_path / f"gateway_run_{self.gw_run_index}.log"
                tail = log_path.read_text(encoding="utf-8", errors="replace")[-3000:] if log_path.exists() else ""
                raise AssertionError(f"Gateway 提前退出 (code={self.gateway_proc.returncode})\n{tail}")
            try:
                with urllib.request.urlopen(f"{self.base_url}/status", timeout=2.0) as resp:
                    if resp.status != 200:
                        return None
                    data = json.loads(resp.read().decode("utf-8"))
                    if data.get("status") == "running" and data.get("pid") == pid:
                        return data
            except OSError:
                return None
            return None

        wait_until(_check, timeout=timeout, interval=0.1, desc=f"gateway pid={pid} /status running")

    def stop_gateway(self, *, sig: int = signal.SIGTERM) -> None:
        if self.gateway_proc is not None:
            pid = self.gateway_proc.pid
            if self.gateway_proc.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, sig)
                try:
                    self.gateway_proc.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(pid, signal.SIGKILL)
                    with contextlib.suppress(ProcessLookupError):
                        os.kill(pid, signal.SIGKILL)
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        self.gateway_proc.wait(timeout=10)
            with contextlib.suppress(ProcessLookupError):
                os.killpg(pid, signal.SIGKILL)
            self.gateway_proc = None
        if self._gw_log is not None:
            self._gw_log.close()
            self._gw_log = None

    def restart_gateway(self, *, sig: int = signal.SIGTERM) -> None:
        self.stop_gateway(sig=sig)
        self.start_gateway()

    def headers(self, *, conv_id: str | None = None) -> dict[str, str]:
        hdrs = authenticated_headers(self.agent_home, user=LOCAL_USER_ID, channel=LOCAL_CHANNEL)
        hdrs["Content-Type"] = "application/json"
        if conv_id:
            hdrs["X-Conversation-Id"] = conv_id
        return hdrs

    def get_json(self, path: str, *, conv_id: str | None = None, timeout: float = 45.0) -> tuple[int, dict[str, Any]]:
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            headers=self.headers(conv_id=conv_id),
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                return exc.code, json.loads(raw)
            except ValueError:
                return exc.code, {"raw": raw}

    def post_json(
        self,
        path: str,
        body: dict[str, Any],
        *,
        conv_id: str | None = None,
        timeout: float = 45.0,
    ) -> tuple[int, dict[str, Any]]:
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers=self.headers(conv_id=conv_id),
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                return exc.code, json.loads(raw)
            except ValueError:
                return exc.code, {"raw": raw}

    def ask(
        self,
        goal: str,
        *,
        conv_id: str = "conv-default",
        message_id: str | None = None,
        input_media: list[dict[str, Any]] | None = None,
        extra: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        meta: dict[str, Any] = {}
        if message_id:
            meta["message_id"] = message_id
        body: dict[str, Any] = {
            "goal": goal,
            "user_id": LOCAL_USER_ID,
            "channel": LOCAL_CHANNEL,
            "conversation_id": conv_id,
        }
        if meta:
            body["metadata"] = meta
        if input_media is not None:
            body["input_media"] = input_media
        if extra:
            body.update(extra)
        return self.post_json("/ask", body, conv_id=conv_id)

    def wait_result(self, request_id: str, *, timeout: float = 45.0) -> dict[str, Any]:
        non_terminal = {"processing", "queued", "pending", "running", "accepted"}
        last_state: list[Any] = [None, None]
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            st, data = self.get_json(f"/result/{urllib.parse.quote(request_id, safe='')}")
            last_state[0] = st
            last_state[1] = data
            if st == 200 and str(data.get("status") or "").lower() not in non_terminal:
                return data
            time.sleep(0.05)
        raise AssertionError(
            f"等待 {timeout}s 后未满足条件：/result/{request_id} terminal; "
            f"last={last_state[0]}:{str(last_state[1])[:180]} llm_calls={len(self.mock_llm.requests)}"
        )

    def ask_and_wait(
        self,
        goal: str,
        *,
        conv_id: str = "conv-default",
        message_id: str | None = None,
        input_media: list[dict[str, Any]] | None = None,
        extra: dict[str, Any] | None = None,
        timeout: float = 45.0,
    ) -> tuple[int, dict[str, Any], dict[str, Any]]:
        st, body = self.ask(
            goal,
            conv_id=conv_id,
            message_id=message_id,
            input_media=input_media,
            extra=extra,
        )
        req_id = str(body.get("request_id") or "")
        if st not in (200, 202) or not req_id:
            return st, body, {}
        res = self.wait_result(req_id, timeout=timeout)
        return st, body, res

    def stream_sse(
        self,
        request_id: str,
        *,
        include: str = "assistant_text_delta,assistant_text_reset,assistant_text_done,workflow_step_progress",
        timeout: float = 15.0,
    ) -> list[dict[str, Any]]:
        url = (
            f"{self.base_url}/client/requests/{urllib.parse.quote(request_id, safe='')}/events"
            f"?include={urllib.parse.quote(include, safe=',')}"
        )
        req = urllib.request.Request(url, headers=self.headers(), method="GET")
        events: list[dict[str, Any]] = []
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                cur_event = ""
                cur_data: list[str] = []
                for raw_line in resp:
                    line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                    if not line:
                        if cur_data:
                            data_str = "\n".join(cur_data)
                            try:
                                parsed = json.loads(data_str)
                            except ValueError:
                                parsed = data_str
                            ev_name = cur_event or "message"
                            events.append({"event": ev_name, "data": parsed})
                            cur_event = ""
                            cur_data = []
                            if ev_name in {"done", "completed", "error"} or (
                                isinstance(parsed, dict)
                                and str(parsed.get("type") or parsed.get("event") or "")
                                in {"assistant_text_done", "done", "completed", "terminal"}
                            ):
                                break
                        continue
                    if line.startswith("event:"):
                        cur_event = line[6:].strip()
                    elif line.startswith("data:"):
                        cur_data.append(line[5:].strip())
        except (TimeoutError, OSError):
            pass
        return events

    def control(
        self,
        command: str,
        *,
        conv_id: str = "conv-default",
        message_id: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        body: dict[str, Any] = {
            "command": command,
            "user_id": LOCAL_USER_ID,
            "channel": LOCAL_CHANNEL,
            "conversation_id": conv_id,
            "metadata": {"message_id": message_id or f"ctrl-{uuid.uuid4().hex[:8]}"},
        }
        return self.post_json("/control", body, conv_id=conv_id)

    def turn_input(
        self,
        goal: str,
        *,
        conv_id: str = "conv-default",
        expected_turn_id: str,
        message_id: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        body: dict[str, Any] = {
            "goal": goal,
            "user_id": LOCAL_USER_ID,
            "channel": LOCAL_CHANNEL,
            "conversation_id": conv_id,
            "metadata": {
                "message_id": message_id or f"ti-{uuid.uuid4().hex[:8]}",
                "expected_turn_id": expected_turn_id,
            },
        }
        return self.post_json("/client/turn-input", body, conv_id=conv_id)

    def turn_stop(self, *, conv_id: str = "conv-default", request_id: str = "") -> tuple[int, dict[str, Any]]:
        body: dict[str, Any] = {
            "user_id": LOCAL_USER_ID,
            "channel": LOCAL_CHANNEL,
            "conversation_id": conv_id,
        }
        if request_id:
            body["request_id"] = request_id
        return self.post_json("/client/turn-stop", body, conv_id=conv_id)

    def history(self, *, conv_id: str = "conv-default", **kwargs: Any) -> tuple[int, dict[str, Any]]:
        body: dict[str, Any] = {
            "user_id": LOCAL_USER_ID,
            "channel": LOCAL_CHANNEL,
            "conversation_id": conv_id,
            **kwargs,
        }
        return self.post_json("/client/history", body, conv_id=conv_id)

    def display_page(
        self,
        *,
        conv_id: str = "conv-default",
        reference: Any,
        page_index: int = 0,
    ) -> tuple[int, dict[str, Any]]:
        body: dict[str, Any] = {
            "user_id": LOCAL_USER_ID,
            "channel": LOCAL_CHANNEL,
            "conversation_id": conv_id,
            "reference": reference,
            "page_index": page_index,
        }
        return self.post_json("/client/display-page", body, conv_id=conv_id)

    def notices(self, *, conv_id: str = "conv-default", **kwargs: Any) -> tuple[int, dict[str, Any]]:
        body: dict[str, Any] = {
            "user_id": LOCAL_USER_ID,
            "channel": LOCAL_CHANNEL,
            "conversation_id": conv_id,
            **kwargs,
        }
        return self.post_json("/client/notices", body, conv_id=conv_id)

    def memory(self, *, operation: str, conv_id: str = "conv-default", **kwargs: Any) -> tuple[int, dict[str, Any]]:
        body: dict[str, Any] = {
            "operation": operation,
            "user_id": LOCAL_USER_ID,
            "channel": LOCAL_CHANNEL,
            "conversation_id": conv_id,
            **kwargs,
        }
        return self.post_json("/client/memory", body, conv_id=conv_id)

    def models(self, *, operation: str, conv_id: str = "conv-default", **kwargs: Any) -> tuple[int, dict[str, Any]]:
        body: dict[str, Any] = {
            "operation": operation,
            "user_id": LOCAL_USER_ID,
            "channel": LOCAL_CHANNEL,
            "conversation_id": conv_id,
            **kwargs,
        }
        return self.post_json("/client/models", body, conv_id=conv_id)

    def permissions(
        self,
        *,
        operation: str,
        conv_id: str = "conv-default",
        **kwargs: Any,
    ) -> tuple[int, dict[str, Any]]:
        body: dict[str, Any] = {
            "operation": operation,
            "user_id": LOCAL_USER_ID,
            "channel": LOCAL_CHANNEL,
            "conversation_id": conv_id,
            **kwargs,
        }
        return self.post_json("/client/permissions", body, conv_id=conv_id)

    def goal_api(self, *, operation: str = "view", conv_id: str = "conv-default", **kwargs: Any) -> tuple[int, dict[str, Any]]:
        body: dict[str, Any] = {
            "operation": operation,
            "user_id": LOCAL_USER_ID,
            "channel": LOCAL_CHANNEL,
            "conversation_id": conv_id,
            **kwargs,
        }
        return self.post_json("/client/goal", body, conv_id=conv_id)


_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_ISO_TS_RE = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?")
_PREFIX_ID_RE = re.compile(r"\b(?:req|thread|msg|evt|turn|run|task|cand|mem|entry|arch|disp|ctrl|ti|sess)_[A-Za-z0-9_-]{6,}\b")
_HYPHEN_ID_RE = re.compile(r"\b(?:req|thread|msg|evt|turn|run|task|cand|mem|entry|arch|disp|ctrl|ti|sess|goal|chatcmpl)-[A-Za-z0-9_-]{6,}\b")
_DURATION_KV_RE = re.compile(r"\bduration_ms=\d+(?:\.\d+)?\b")
_JSON_EPOCH_RE = re.compile(r'"(?:updated_at|created_at|started_at|completed_at|saved_at|timestamp)":\s*\d+(?:\.\d+)?')


def normalize_text(
    text: str,
    *,
    home_dir: Path | None = None,
    workspace_dir: Path | None = None,
    tmp_path: Path | None = None,
    port: int | None = None,
    llm_port: int | None = None,
) -> str:
    out = text
    if home_dir is not None:
        out = out.replace(str(home_dir), "<HOME>")
    if workspace_dir is not None:
        out = out.replace(str(workspace_dir), "<WORKSPACE>")
    if tmp_path is not None:
        out = out.replace(str(tmp_path), "<TMP>")
    if port is not None:
        out = out.replace(f"127.0.0.1:{port}", "127.0.0.1:<GW_PORT>")
    if llm_port is not None:
        out = out.replace(f"127.0.0.1:{llm_port}", "127.0.0.1:<LLM_PORT>")
    out = _ISO_TS_RE.sub("<TS>", out)
    out = _UUID_RE.sub("<UUID>", out)
    out = _PREFIX_ID_RE.sub("<ID>", out)
    out = _HYPHEN_ID_RE.sub("<ID>", out)
    out = _DURATION_KV_RE.sub("duration_ms=<NUM>", out)
    out = _JSON_EPOCH_RE.sub(lambda m: m.group(0).split(":")[0] + ":<TS>", out)
    return out


_DYNAMIC_KEYS = frozenset(
    {
        "request_id",
        "thread_id",
        "message_id",
        "turn_id",
        "run_id",
        "task_id",
        "entry_id",
        "candidate_id",
        "event_stream_id",
        "created_at",
        "updated_at",
        "started_at",
        "completed_at",
        "finished_at",
        "ended_at",
        "captured_at",
        "published_at",
        "sampled_at_ns",
        "lease_heartbeat_at",
        "lease_started_at",
        "lease_expires_at",
        "lease_owner",
        "lease_id",
        "attempt_id",
        "worker_id",
        "timestamp",
        "at",
        "deadline_at",
        "saved_at",
        "output_tps",
        "pid",
        "uptime_seconds",
        "duration_seconds",
        "duration_ms",
        "elapsed_ms",
        "latency_ms",
        "progress_path",
        "profile_id",
        "session_id",
        "conversation_thread_id",
        "message_cursor",
    }
)

_TIMING_SUFFIXES = ("_ms", "_seconds", "_ns")


def _is_dynamic_timing_key(key: str, val: Any) -> bool:
    if key in _DYNAMIC_KEYS:
        return True
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        if key.endswith(_TIMING_SUFFIXES):
            return True
    return False


def normalize_obj(
    obj: Any,
    *,
    home_dir: Path | None = None,
    workspace_dir: Path | None = None,
    tmp_path: Path | None = None,
    port: int | None = None,
    llm_port: int | None = None,
) -> Any:
    if isinstance(obj, str):
        return normalize_text(
            obj,
            home_dir=home_dir,
            workspace_dir=workspace_dir,
            tmp_path=tmp_path,
            port=port,
            llm_port=llm_port,
        )
    if isinstance(obj, (list, tuple)):
        return [
            normalize_obj(
                x,
                home_dir=home_dir,
                workspace_dir=workspace_dir,
                tmp_path=tmp_path,
                port=port,
                llm_port=llm_port,
            )
            for x in obj
        ]
    if isinstance(obj, dict):
        res: dict[str, Any] = {}
        for k, v in obj.items():
            if k == "cache_counted_calls" and isinstance(v, list):
                res[k] = ["<CALL_HASH>" for _ in v]
            elif _is_dynamic_timing_key(k, v):
                if v is None or v == "":
                    res[k] = v
                elif isinstance(v, (int, float)):
                    res[k] = "<NUM>"
                else:
                    res[k] = f"<{k.upper()}>"
            else:
                res[k] = normalize_obj(
                    v,
                    home_dir=home_dir,
                    workspace_dir=workspace_dir,
                    tmp_path=tmp_path,
                    port=port,
                    llm_port=llm_port,
                )
        return res
    return obj
