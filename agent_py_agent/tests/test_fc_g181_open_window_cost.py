"""G181 防退化上限测试：4 个已发过话的终端窗口静置时，Gateway 每秒文件调用上限校验。

测量口径与 g177 一致：
  - 真实 Gateway 子进程，通过 PYTHONPATH 注入 sitecustomize.py 拦截 10 个 os.* 文件调用
    （open/stat/lstat/fstat/scandir/listdir/mkdir/unlink/rename/fsync），忽略 /proc/self/fd/N；
  - 4 个终端窗口全部归属本机 owner main（X-User-Id=local-agent, X-Channel=chat），各自独立
    conversation_id，各先发 2 个问题拿到假模型回复，再按 cli/chat_parts/tui_threading.py 与
    cli/chat_client_context.py 的真实周期请求、参数和退避节奏（5s->5s->10s->20s->30s，
    POST /client/agent-permission renew_consumer + POST /client/notices wait=0.75）持续静置；
  - 先静置 120 秒进入 30s 稳态退避，再实测 60 秒；
  - 新版基线（1611428f9）场景 3 实测为 178.695 次/秒，本测试设定上限 = 实测值 + 30% 余量 = 232.3 次/秒。
"""

from __future__ import annotations

import collections
import contextlib
import json
import os
import signal
import socket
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
from agent_py_agent.agent.gateway_parts.local_client_token import (
    load_local_client_credential,
)

pytestmark = pytest.mark.slow  # 真网关开着四个窗口逐段数次数，四五分钟

TERMINAL_STATUSES = frozenset({"done", "failed", "cancelled", "interrupted", "work_pending"})

# 新版（1611428f9）场景 3 实测 178.695 次/秒；+30% 防退化余量 = 232.3 次/秒
SCENARIO_3_BASELINE_CALLS_PER_SEC = 178.695
SCENARIO_3_MAX_CALLS_PER_SEC = round(SCENARIO_3_BASELINE_CALLS_PER_SEC * 1.30, 1)


SITECUSTOMIZE_TEMPLATE = r'''
import atexit
import collections
import json
import os
import sys
import threading
import time

if sys.platform == "darwin":
    import fcntl
else:
    fcntl = None

_WATCH_ROOT = os.environ.get("G181_WATCH_ROOT", "").strip()
_STATS_FILE = os.environ.get("G181_STATS_FILE", "").strip()

if _WATCH_ROOT and _STATS_FILE:
    _ROOT_STR = os.path.abspath(_WATCH_ROOT)
    _ROOT_PREFIX = _ROOT_STR + os.sep
    _SELF_FILE = os.path.abspath(__file__)

    _TRACKED_FUNCS = (
        "open",
        "stat",
        "lstat",
        "fstat",
        "scandir",
        "listdir",
        "mkdir",
        "unlink",
        "rename",
        "fsync",
    )
    _ORIG = {name: getattr(os, name) for name in _TRACKED_FUNCS}
    _ORIG_READLINK = os.readlink
    _ORIG_OPEN = _ORIG["open"]

    _LOCK = threading.Lock()
    _TOTAL = 0
    _BY_SITE = collections.Counter()
    _BUCKET_START = time.time()
    _STOP_EVENT = threading.Event()
    _FLUSHER_NAME = "g181-stats-flusher"

    def _in_root(path_str):
        return path_str == _ROOT_STR or path_str.startswith(_ROOT_PREFIX)

    def _resolve_fd(fd):
        if sys.platform == "darwin" and fcntl is not None:
            try:
                buf = fcntl.fcntl(fd, fcntl.F_GETPATH, b"\x00" * 1024)
            except OSError:
                return None
            raw = os.fsdecode(buf.split(b"\x00", 1)[0])
            if not raw or raw.startswith("/proc/self/fd/"):
                return None
            return os.path.normpath(raw)
        try:
            target = _ORIG_READLINK(f"/proc/self/fd/{fd}")
        except OSError:
            return None
        if not target or target.startswith("/proc/self/fd/"):
            return None
        return target

    def _resolve_path_arg(arg, dir_fd=None):
        if isinstance(arg, int):
            return _resolve_fd(arg)
        try:
            raw = os.fspath(arg)
        except TypeError:
            return None
        if isinstance(raw, bytes):
            raw = os.fsdecode(raw)
        if not raw or raw.startswith("/proc/self/fd/"):
            return None
        if os.path.isabs(raw):
            return os.path.normpath(raw)
        if dir_fd is not None:
            base = _resolve_fd(dir_fd)
            if base is not None:
                return os.path.normpath(os.path.join(base, raw))
        return os.path.abspath(raw)

    def _caller_site():
        frame = sys._getframe(2)
        fallback = None
        while frame is not None:
            co_filename = frame.f_code.co_filename
            if co_filename and not co_filename.startswith("<"):
                filename = os.path.abspath(co_filename)
                if filename != _SELF_FILE:
                    site = f"{os.path.basename(filename)}:{frame.f_code.co_name}"
                    if fallback is None:
                        fallback = site
                    if "agent_py_agent" in filename and "/tests/" not in filename:
                        return site
            frame = frame.f_back
        return fallback or "<unknown>:<unknown>"

    def _record(path_str):
        global _TOTAL
        if path_str is None or path_str.startswith("/proc/self/fd/"):
            return
        if not _in_root(path_str):
            return
        tname = threading.current_thread().name
        if tname == _FLUSHER_NAME:
            return
        key = f"{tname}\t{_caller_site()}"
        with _LOCK:
            _TOTAL += 1
            _BY_SITE[key] += 1

    def _make_wrapper(func_name, orig):
        if func_name == "rename":
            def _wrapped_rename(src, dst, *args, **kwargs):
                src_p = _resolve_path_arg(src, kwargs.get("src_dir_fd"))
                dst_p = _resolve_path_arg(dst, kwargs.get("dst_dir_fd"))
                _record(src_p if (src_p and _in_root(src_p)) else dst_p)
                return orig(src, dst, *args, **kwargs)
            return _wrapped_rename

        if func_name in ("fstat", "fsync"):
            def _wrapped_fd(fd, *args, **kwargs):
                _record(_resolve_fd(fd))
                return orig(fd, *args, **kwargs)
            return _wrapped_fd

        def _wrapped_path(*args, **kwargs):
            if args:
                _record(_resolve_path_arg(args[0], kwargs.get("dir_fd")))
            return orig(*args, **kwargs)

        return _wrapped_path

    def _flush_once():
        global _TOTAL, _BY_SITE, _BUCKET_START
        now = time.time()
        with _LOCK:
            ts_start = _BUCKET_START
            _BUCKET_START = now
            total = _TOTAL
            by_site = dict(_BY_SITE)
            _TOTAL = 0
            _BY_SITE = collections.Counter()
        dur = max(0.001, now - ts_start)
        line = (
            json.dumps(
                {
                    "ts_start": ts_start,
                    "ts_end": now,
                    "dur": dur,
                    "total": total,
                    "by_site": by_site,
                },
                ensure_ascii=False,
            )
            + "\n"
        ).encode("utf-8")
        fd = _ORIG_OPEN(_STATS_FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)

    def _flusher_loop():
        next_tick = time.monotonic() + 1.0
        while not _STOP_EVENT.is_set():
            wait_s = max(0.01, next_tick - time.monotonic())
            if _STOP_EVENT.wait(timeout=wait_s):
                break
            _flush_once()
            next_tick += 1.0

    for _name, _orig_fn in _ORIG.items():
        _wrapped = _make_wrapper(_name, _orig_fn)
        setattr(os, _name, _wrapped)
        for _sup_name in ("supports_dir_fd", "supports_fd", "supports_follow_symlinks"):
            _sup_set = getattr(os, _sup_name, None)
            if isinstance(_sup_set, set) and _orig_fn in _sup_set:
                _sup_set.add(_wrapped)

    _THREAD = threading.Thread(target=_flusher_loop, name=_FLUSHER_NAME, daemon=True)
    _THREAD.start()

    def _shutdown_flusher():
        _STOP_EVENT.set()
        _flush_once()

    atexit.register(_shutdown_flusher)
'''


class _MockLLMServer:
    def __init__(self) -> None:
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def api_base(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{self._server.server_port}/v1"

    def start(self) -> None:
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                is_stream = bool(payload.get("stream"))
                text = "G181_OK"
                if is_stream:
                    chunks = [
                        {
                            "id": "g181-msg",
                            "object": "chat.completion.chunk",
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {"role": "assistant", "content": text},
                                    "finish_reason": None,
                                }
                            ],
                        },
                        {
                            "id": "g181-msg",
                            "object": "chat.completion.chunk",
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                        },
                    ]
                    body = (
                        "".join(f"data: {json.dumps(c)}\n\n" for c in chunks)
                        + "data: [DONE]\n\n"
                    ).encode("utf-8")
                    mime = "text/event-stream"
                else:
                    body = json.dumps(
                        {
                            "id": "g181-msg",
                            "object": "chat.completion",
                            "choices": [
                                {
                                    "index": 0,
                                    "message": {"role": "assistant", "content": text},
                                    "finish_reason": "stop",
                                }
                            ],
                            "usage": {
                                "prompt_tokens": 10,
                                "completion_tokens": 4,
                                "total_tokens": 14,
                            },
                        }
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


@dataclass(frozen=True)
class _ClientIdentity:
    user_id: str
    conversation_id: str
    channel: str


@dataclass
class _GatewayRunner:
    tmp_path: Path
    mock_llm: _MockLLMServer
    port: int = field(default_factory=_free_port)
    process: subprocess.Popen | None = None
    _log_handle: Any = None
    _token: str = ""

    @property
    def agent_home(self) -> Path:
        return self.tmp_path / "agent_home"

    @property
    def proc_home(self) -> Path:
        return self.tmp_path / "proc_home"

    @property
    def workspace_dir(self) -> Path:
        return self.tmp_path / "workspace"

    @property
    def config_path(self) -> Path:
        return self.tmp_path / "agent.yaml"

    @property
    def stats_file(self) -> Path:
        return self.tmp_path / "g181_stats.jsonl"

    @property
    def hook_dir(self) -> Path:
        return self.tmp_path / "_sitecustomize"

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        self.agent_home.mkdir(parents=True, exist_ok=True)
        self.proc_home.mkdir(parents=True, exist_ok=True)
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        self.hook_dir.mkdir(parents=True, exist_ok=True)
        (self.hook_dir / "sitecustomize.py").write_text(
            SITECUSTOMIZE_TEMPLATE, encoding="utf-8"
        )
        self.config_path.write_text(
            "\n".join(
                [
                    f"gateway_port: {self.port}",
                    "gateway_bind_host: 127.0.0.1",
                    f"my_agent_home: {self.agent_home}",
                    "model_backend: openai_compatible",
                    "model_name: g181-mock-model",
                    f"api_base: {self.mock_llm.api_base}",
                    "api_key: g181-test-key",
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
                    "gateway_max_workers: 6",
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        repo_root = str(Path(agent_py_agent.__file__).resolve().parents[1])
        py_paths = [str(self.hook_dir), repo_root]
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
        env["XDG_CONFIG_HOME"] = str(self.proc_home / ".config")
        env["XDG_CACHE_HOME"] = str(self.proc_home / ".cache")
        env["XDG_STATE_HOME"] = str(self.proc_home / ".state")
        env["TMPDIR"] = str(self.tmp_path)
        env["PYTHONNOUSERSITE"] = "1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["G181_WATCH_ROOT"] = str(self.agent_home)
        env["G181_STATS_FILE"] = str(self.stats_file)
        env.pop("MY_AGENT_HOSTING_GATEWAY_PID", None)

        log_path = self.tmp_path / "gateway.log"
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
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=self._log_handle,
            stderr=subprocess.STDOUT,
            close_fds=True,
            start_new_session=True,
        )
        self._wait_ready()
        self._token = load_local_client_credential(self.agent_home)

    def _wait_ready(self, *, timeout: float = 45.0) -> None:
        assert self.process is not None
        pid = self.process.pid
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                log_path = self.tmp_path / "gateway.log"
                tail = (
                    log_path.read_text(encoding="utf-8", errors="replace")[-3000:]
                    if log_path.exists()
                    else ""
                )
                raise AssertionError(f"Gateway 提前退出 (code={self.process.returncode})\n{tail}")
            try:
                with urllib.request.urlopen(f"{self.base_url}/status", timeout=1.0) as resp:
                    if resp.status == 200:
                        data = json.loads(resp.read().decode("utf-8"))
                        if data.get("status") == "running" and data.get("pid") == pid:
                            return
            except OSError:
                pass
            time.sleep(0.05)
        raise AssertionError(f"等待 {timeout}s 后 Gateway 未就绪")

    def stop(self) -> None:
        if self.process is not None:
            pid = self.process.pid
            if self.process.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    self.process.send_signal(signal.SIGTERM)
                try:
                    self.process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(pid, signal.SIGKILL)
                    self.process.wait(timeout=5)
            self.process = None
        if self._log_handle is not None:
            self._log_handle.close()
            self._log_handle = None

    def http_json(
        self,
        method: str,
        path: str,
        user: _ClientIdentity,
        body: dict[str, Any] | None = None,
        *,
        timeout: float = 15.0,
    ) -> tuple[int, dict[str, Any]]:
        headers = {
            "X-Gateway-Token": self._token,
            "X-User-Id": user.user_id,
            "X-Channel": user.channel,
            "Content-Type": "application/json",
        }
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}{path}", data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw) if raw else {}
            except ValueError:
                parsed = {"raw": raw}
            return exc.code, parsed
        except (urllib.error.URLError, OSError, ValueError):
            return 0, {}

    def configure_user_model(self, user: _ClientIdentity) -> None:
        profile_id = str(uuid.uuid4())
        st, body = self.http_json(
            "POST",
            "/client/models",
            user,
            {
                "operation": "add",
                "conversation_id": user.conversation_id,
                "profile_id": profile_id,
                "profile": {
                    "model_backend": "openai_compatible",
                    "model_name": "g181-mock-model",
                    "api_base": self.mock_llm.api_base,
                    "api_key": "g181-test-key",
                    "model_context_window_tokens": 96000,
                },
            },
        )
        assert st == 200 and body.get("ok") is True, f"add model failed: {st} {body}"
        for op in ("set_default", "select"):
            st2, body2 = self.http_json(
                "POST",
                "/client/models",
                user,
                {
                    "operation": op,
                    "conversation_id": user.conversation_id,
                    "profile_id": profile_id,
                },
            )
            assert st2 == 200 and body2.get("ok") is True, f"{op} model failed: {st2} {body2}"

    def ask_and_wait(self, user: _ClientIdentity, goal: str, tag: str) -> None:
        st, body = self.http_json(
            "POST",
            "/ask",
            user,
            {
                "goal": goal,
                "conversation_id": user.conversation_id,
                "metadata": {"message_id": f"msg-{tag}"},
            },
        )
        assert st in (200, 202), f"POST /ask failed: {st} {body}"
        req_id = str(body.get("request_id") or "").strip()
        assert req_id, f"missing request_id: {body}"
        deadline = time.monotonic() + 45.0
        while time.monotonic() < deadline:
            st2, res = self.http_json("GET", f"/result/{req_id}", user, timeout=10.0)
            if st2 == 200 and str(res.get("status") or "") in TERMINAL_STATUSES:
                assert res.get("ok") is True and res.get("status") == "done", f"ask failed: {res}"
                return
            time.sleep(0.1)
        raise AssertionError(f"request_id={req_id} 超时未终态")


class _IdleTerminalWindow:
    """精确复刻 cli/chat_parts/tui_threading.py 空闲轮询与审批续租。"""

    def __init__(self, gw: _GatewayRunner, session_id: str) -> None:
        self.gw = gw
        self.session_id = session_id
        self.user = _ClientIdentity("local-agent", session_id, "chat")
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.notice_requests = 0
        self.renew_requests = 0

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._run, name=f"g181-tui-{self.session_id}", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None

    def _run(self) -> None:
        after = 0
        event_after = 0
        event_stream_id = ""
        cursor_thread = ""
        idle_backoff = 0.0
        failure_delay = 0.5
        renew_at = 0.0

        while not self._stop.is_set():
            before_state = (after, event_after, event_stream_id, cursor_thread)
            now = time.monotonic()
            if now >= renew_at:
                renew_at = now + 7.5
                self.renew_requests += 1
                self.gw.http_json(
                    "POST",
                    "/client/agent-permission",
                    self.user,
                    {
                        "action": "renew_consumer",
                        "conversation_id": self.session_id,
                        "user_id": "local-agent",
                        "channel": "chat",
                    },
                    timeout=2.0,
                )
            if self._stop.is_set():
                break

            wait_seconds = 0.75 if cursor_thread else 0.0
            payload: dict[str, Any] = {
                "after": after,
                "event_after": event_after,
                "event_stream_id": event_stream_id,
                "cursor_thread_id": cursor_thread,
                "client_capabilities": {
                    "tool_approval": True,
                    "foreground_messages": True,
                    "foreground_transcript": True,
                    "display_checkpoints": True,
                },
                "user_id": "local-agent",
                "channel": "chat",
                "conversation_id": self.session_id,
            }
            if wait_seconds > 0:
                payload["wait"] = wait_seconds
            else:
                payload["client_timeout_seconds"] = 5.0

            self.notice_requests += 1
            status, body = self.gw.http_json(
                "POST", "/client/notices", self.user, payload, timeout=5.0 + wait_seconds
            )
            ok = 200 <= status < 300 and isinstance(body, dict) and body.get("ok") is True
            if ok:
                new_tid = str(body.get("thread_id") or "").strip()
                if new_tid and new_tid != cursor_thread:
                    if cursor_thread or after:
                        cursor_thread = new_tid
                        after = 0
                    else:
                        cursor_thread = new_tid
                        if type(body.get("cursor")) is int and body["cursor"] >= after:
                            after = body["cursor"]
                else:
                    if type(body.get("cursor")) is int and body["cursor"] >= after:
                        after = body["cursor"]
                if isinstance(body.get("event_stream_id"), str):
                    event_stream_id = body["event_stream_id"]
                if type(body.get("event_cursor")) is int and body["event_cursor"] >= 0:
                    event_after = body["event_cursor"]

                after_state = (after, event_after, event_stream_id, cursor_thread)
                unchanged = after_state == before_state
                idle_backoff = (
                    min(30.0, idle_backoff * 2.0) if idle_backoff else 2.5
                ) if unchanged else 0.0
                delay = max(5.0, idle_backoff)
                failure_delay = 0.5
            else:
                delay = failure_delay
                idle_backoff = 0.0
                failure_delay = min(8.0, delay * 2.0)

            if self._stop.wait(timeout=delay):
                break


def _parse_window_calls(
    stats_file: Path, win_start: float, win_end: float
) -> tuple[int, float, list[tuple[str, int]]]:
    buckets = 0
    covered = 0.0
    total = 0
    by_site: collections.Counter[str] = collections.Counter()
    for line in stats_file.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        rec = json.loads(line)
        if float(rec["ts_start"]) >= win_start and float(rec["ts_end"]) <= win_end:
            buckets += 1
            covered += float(rec["dur"])
            total += int(rec["total"])
            for k, v in rec.get("by_site", {}).items():
                by_site[k] += int(v)
    denom = covered if covered > 0 else max(0.001, win_end - win_start)
    return buckets, total / denom, by_site.most_common(10)


def test_fc_g181_four_open_windows_idle_file_syscall_upper_bound(tmp_path: Path) -> None:
    """场景 3（4 个已发言窗口静置 120s 后实测 60s）每秒文件调用不得超过基线 + 30%。"""
    mock_llm = _MockLLMServer()
    mock_llm.start()
    gw = _GatewayRunner(tmp_path=tmp_path, mock_llm=mock_llm)
    windows: list[_IdleTerminalWindow] = []
    try:
        gw.start()
        win_users = [
            _ClientIdentity("local-agent", f"tui-win-{i}", "chat") for i in range(1, 5)
        ]
        gw.configure_user_model(win_users[0])
        for idx, wu in enumerate(win_users, start=1):
            gw.ask_and_wait(wu, f"窗口{idx} 第1个问题", f"w{idx}-q1")
            gw.ask_and_wait(wu, f"窗口{idx} 第2个问题", f"w{idx}-q2")

        assert (gw.agent_home / "owners" / "local" / "main").is_dir()

        for wu in win_users:
            w = _IdleTerminalWindow(gw, wu.conversation_id)
            w.start()
            windows.append(w)

        time.sleep(120.0)

        notice_before = sum(w.notice_requests for w in windows)
        renew_before = sum(w.renew_requests for w in windows)
        win_start = time.time()
        time.sleep(60.0)
        win_end = time.time()
        notice_in_win = sum(w.notice_requests for w in windows) - notice_before
        renew_in_win = sum(w.renew_requests for w in windows) - renew_before
        time.sleep(1.2)

        buckets, calls_per_sec, top10 = _parse_window_calls(gw.stats_file, win_start, win_end)
        assert buckets >= 50, f"采样桶数不足: {buckets}"
        assert notice_in_win >= 4, f"60s 内 4 个窗口的 /client/notices 请求过少: {notice_in_win}"
        assert renew_in_win >= 4, f"60s 内 4 个窗口的 renew_consumer 请求过少: {renew_in_win}"
        assert calls_per_sec <= SCENARIO_3_MAX_CALLS_PER_SEC, (
            f"场景 3 静置文件调用 {calls_per_sec:.2f}/s 超过防退化上限 "
            f"{SCENARIO_3_MAX_CALLS_PER_SEC}/s (基线 {SCENARIO_3_BASELINE_CALLS_PER_SEC}/s + 30%); "
            f"Top 10={top10}"
        )
    finally:
        for w in windows:
            w.stop()
        gw.stop()
        mock_llm.close()
