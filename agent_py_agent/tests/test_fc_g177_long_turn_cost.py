"""G177 长等待后台成本上限测试（真实 Gateway 子进程 + sitecustomize.py 计数）。

基线来自本任务在新版（lead/fc-integ，62a65f0bf）上 5 种场景的实测均值，上限为实测值 * 1.3：
- idle_60s:         34.75 calls/s -> 上限 45.18 calls/s
- slow_think_20s:   26.22 calls/s -> 上限 34.09 calls/s
- stream_20s:       39.16 calls/s -> 上限 50.91 calls/s
- tool_sleep_15s:   87.53 calls/s -> 上限 113.79 calls/s（2026-12-25 命令真的在沙箱里跑完 15 秒时量的；
                    先前的 33.43 是沙箱起不来、命令没有跑。一条命令的固定准备约 1,300 次，摊在这 15 秒里）
- concurrent_3x20s: 49.23 calls/s -> 上限 64.00 calls/s
"""

from __future__ import annotations

import collections
import contextlib
import json
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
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

import pytest

import agent_py_agent
from agent_py_agent.agent.gateway_parts.local_client_token import (
    load_local_client_credential,
)
from agent_py_agent.agent.tooling.sandbox import probe_sandbox

pytestmark = pytest.mark.slow  # 真网关里一个回合想二十秒，逐秒数次数

TERMINAL_STATUSES = frozenset({"done", "failed", "cancelled", "interrupted", "work_pending"})
BUDGET_HEADROOM = 1.3

# 新版实测基线（calls/sec）
MEASURED_BASELINES: dict[str, float] = {
    "idle_60s": 34.75,
    "slow_think_20s": 26.22,
    "stream_20s": 39.16,
    "tool_sleep_15s": 87.53,
    "concurrent_3x20s": 49.23,
}

# ---------------------------------------------------------------------------
# SQLite WAL 帧头直接解析（不打开主 .db 文件）
# ---------------------------------------------------------------------------
_WAL_HEADER_SIZE = 32
_WAL_FRAME_HEADER_SIZE = 24
_WAL_MAGIC_VALUES = (0x377F0682, 0x377F0683)


@dataclass(frozen=True)
class WalSnapshot:
    exists: bool
    checkpoint_seq: int
    salt1: int
    salt2: int
    valid_frames: int
    commit_count: int


def snapshot_wal(db_path: Path) -> WalSnapshot:
    wal_path = Path(f"{db_path}-wal")
    if not wal_path.exists():
        return WalSnapshot(False, 0, 0, 0, 0, 0)
    data = wal_path.read_bytes()
    if len(data) < _WAL_HEADER_SIZE:
        return WalSnapshot(True, 0, 0, 0, 0, 0)
    magic, _fmt, page_size, checkpoint_seq, salt1, salt2 = struct.unpack(">IIIIII", data[:24])
    if magic not in _WAL_MAGIC_VALUES or page_size < 512:
        return WalSnapshot(True, checkpoint_seq, salt1, salt2, 0, 0)
    frame_stride = _WAL_FRAME_HEADER_SIZE + page_size
    offset = _WAL_HEADER_SIZE
    valid_frames = 0
    commit_count = 0
    total_len = len(data)
    while offset + frame_stride <= total_len:
        _page_no, db_size_pages, f_salt1, f_salt2 = struct.unpack(
            ">IIII", data[offset : offset + 16]
        )
        if f_salt1 != salt1 or f_salt2 != salt2:
            break
        valid_frames += 1
        if db_size_pages != 0:
            commit_count += 1
        offset += frame_stride
    return WalSnapshot(True, checkpoint_seq, salt1, salt2, valid_frames, commit_count)


def wal_delta(before: WalSnapshot, after: WalSnapshot) -> tuple[int, int]:
    if not after.exists:
        return 0, 0
    if before.exists and before.salt1 == after.salt1 and before.salt2 == after.salt2:
        return (
            max(0, after.commit_count - before.commit_count),
            max(0, after.valid_frames - before.valid_frames),
        )
    return after.commit_count, after.valid_frames


def snapshot_db_group(root: Path, filename: str) -> dict[str, WalSnapshot]:
    snaps: dict[str, WalSnapshot] = {}
    if not root.exists():
        return snaps
    for p in sorted(root.rglob(filename)):
        if p.is_file():
            snaps[str(p)] = snapshot_wal(p)
    return snaps


def diff_db_group(
    before: dict[str, WalSnapshot], after: dict[str, WalSnapshot]
) -> tuple[int, int]:
    commits = 0
    pages = 0
    empty = WalSnapshot(False, 0, 0, 0, 0, 0)
    for key, after_snap in after.items():
        c, p = wal_delta(before.get(key, empty), after_snap)
        commits += c
        pages += p
    return commits, pages


# ---------------------------------------------------------------------------
# sitecustomize.py 注入模板：拦截 10 个 os.* 函数，按线程名+调用点每秒刷盘
# ---------------------------------------------------------------------------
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

_WATCH_ROOT = os.environ.get("G177_WATCH_ROOT", "").strip()
_STATS_FILE = os.environ.get("G177_STATS_FILE", "").strip()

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
    _BY_FUNC = collections.Counter()
    _BY_SITE = collections.Counter()
    _BUCKET_START = time.time()
    _STOP_EVENT = threading.Event()
    _FLUSHER_NAME = "g177-stats-flusher"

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

    def _record(func_name, path_str):
        global _TOTAL
        if path_str is None or path_str.startswith("/proc/self/fd/"):
            return
        if not _in_root(path_str):
            return
        tname = threading.current_thread().name
        if tname == _FLUSHER_NAME:
            return
        site = _caller_site()
        key = f"{tname}\t{site}"
        with _LOCK:
            _TOTAL += 1
            _BY_FUNC[func_name] += 1
            _BY_SITE[key] += 1

    def _make_wrapper(func_name, orig):
        if func_name == "rename":
            def _wrapped_rename(src, dst, *args, **kwargs):
                src_p = _resolve_path_arg(src, kwargs.get("src_dir_fd"))
                dst_p = _resolve_path_arg(dst, kwargs.get("dst_dir_fd"))
                chosen = src_p if (src_p and _in_root(src_p)) else dst_p
                _record("rename", chosen)
                return orig(src, dst, *args, **kwargs)
            return _wrapped_rename

        if func_name in ("fstat", "fsync"):
            def _wrapped_fd(fd, *args, **kwargs):
                _record(func_name, _resolve_fd(fd))
                return orig(fd, *args, **kwargs)
            return _wrapped_fd

        def _wrapped_path(*args, **kwargs):
            if args:
                _record(func_name, _resolve_path_arg(args[0], kwargs.get("dir_fd")))
            return orig(*args, **kwargs)

        return _wrapped_path

    def _flush_once():
        global _TOTAL, _BY_FUNC, _BY_SITE, _BUCKET_START
        now = time.time()
        with _LOCK:
            ts_start = _BUCKET_START
            _BUCKET_START = now
            total = _TOTAL
            by_func = dict(_BY_FUNC)
            by_site = dict(_BY_SITE)
            _TOTAL = 0
            _BY_FUNC = collections.Counter()
            _BY_SITE = collections.Counter()
        dur = max(0.001, now - ts_start)
        line = (
            json.dumps(
                {
                    "ts_start": ts_start,
                    "ts_end": now,
                    "dur": dur,
                    "total": total,
                    "by_func": by_func,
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


# 无特权容器内 bwrap 无法创建 user namespace 时的测试专用 shim（仅当真实 bwrap 不可用时启用）
_CONTAINER_BWRAP_SHIM = (
    "#!/bin/sh\n"
    'case "$1" in\n'
    "  --version) echo 'bubblewrap 0.9.0'; exit 0 ;;\n"
    "  --help) echo '--ro-bind-data --perms'; exit 0 ;;\n"
    "esac\n"
    "chdir_target=''\n"
    "while [ $# -gt 0 ]; do\n"
    '  if [ "$1" = \'--chdir\' ]; then chdir_target="$2"; shift 2; continue; fi\n'
    '  if [ "$1" = \'--\' ]; then shift; break; fi\n'
    "  shift\n"
    "done\n"
    'if [ -n "$chdir_target" ] && [ -d "$chdir_target" ]; then cd "$chdir_target"; fi\n'
    'case "$*" in\n'
    "  *'printf sandbox-ready > ./probe-ok'*) printf sandbox-ready > ./probe-ok; exit 0 ;;\n"
    "esac\n"
    'exec "$@"\n'
)


# ---------------------------------------------------------------------------
# OpenAI 兼容假模型
# ---------------------------------------------------------------------------
def _extract_tag(text: str) -> str:
    for part in text.split():
        if part.startswith("TAG_"):
            return part.strip(".,;:!?[]()")
    return ""


class G177MockLLMServer:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._stop_event = threading.Event()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.entered_tags: dict[str, float] = {}
        self.active_slow_tags: set[str] = set()
        self.stream_finished_tags: dict[str, float] = {}
        self.tool_call_sent_tags: dict[str, float] = {}
        self.tool_result_received_tags: dict[str, float] = {}
        self.tool_result_contents: dict[str, str] = {}

    @property
    def api_base(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{self._server.server_port}/v1"

    def wait_for_entered(self, tag: str, *, timeout: float = 90.0) -> float:
        deadline = time.monotonic() + timeout
        with self._lock:
            while time.monotonic() < deadline:
                if tag in self.entered_tags:
                    return self.entered_tags[tag]
                self._cond.wait(timeout=min(0.1, max(0.01, deadline - time.monotonic())))
        raise AssertionError(f"等待 {timeout}s 后假模型未收到 {tag}")

    def wait_for_all_active_slow(self, tags: list[str], *, timeout: float = 90.0) -> None:
        deadline = time.monotonic() + timeout
        target = set(tags)
        with self._lock:
            while time.monotonic() < deadline:
                if target.issubset(self.active_slow_tags):
                    return
                self._cond.wait(timeout=min(0.05, max(0.01, deadline - time.monotonic())))
        raise AssertionError(
            f"等待 {timeout}s 后未同时观察到 {tags} 进入慢思考；当前活跃={sorted(self.active_slow_tags)}"
        )

    def wait_for_stream_finished(self, tag: str, *, timeout: float = 90.0) -> float:
        deadline = time.monotonic() + timeout
        with self._lock:
            while time.monotonic() < deadline:
                if tag in self.stream_finished_tags:
                    return self.stream_finished_tags[tag]
                self._cond.wait(timeout=min(0.1, max(0.01, deadline - time.monotonic())))
        raise AssertionError(f"等待 {timeout}s 后流式回复未完成: {tag}")

    def wait_for_tool_call_sent(self, tag: str, *, timeout: float = 90.0) -> float:
        deadline = time.monotonic() + timeout
        with self._lock:
            while time.monotonic() < deadline:
                if tag in self.tool_call_sent_tags:
                    return self.tool_call_sent_tags[tag]
                self._cond.wait(timeout=min(0.1, max(0.01, deadline - time.monotonic())))
        raise AssertionError(f"等待 {timeout}s 后未发出 tool_call: {tag}")

    def wait_for_tool_result_received(self, tag: str, *, timeout: float = 90.0) -> float:
        deadline = time.monotonic() + timeout
        with self._lock:
            while time.monotonic() < deadline:
                if tag in self.tool_result_received_tags:
                    return self.tool_result_received_tags[tag]
                self._cond.wait(timeout=min(0.1, max(0.01, deadline - time.monotonic())))
        raise AssertionError(f"等待 {timeout}s 后未收到 tool 结果回传: {tag}")

    def start(self) -> None:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                payload = json.loads(raw.decode("utf-8"))
                messages = payload.get("messages") or []
                is_stream = bool(payload.get("stream"))
                has_tool_result = any(
                    isinstance(m, dict) and m.get("role") == "tool" for m in messages
                )
                user_texts = [
                    str(m.get("content") or "")
                    for m in messages
                    if isinstance(m, dict) and m.get("role") == "user"
                ]
                last_user = ""
                for text in reversed(user_texts):
                    if _extract_tag(text):
                        last_user = text
                        break
                if not last_user and user_texts:
                    last_user = user_texts[-1]
                tag = _extract_tag(last_user)

                if (
                    "my_agent_capability_probe" in last_user
                    or "my_agent_unlisted_probe_" in last_user
                ):
                    m = re.search(
                        r"Call\s+(\S+)\s+exactly once with nonce\s+([0-9a-fA-F]+)",
                        last_user,
                    )
                    probe_name = m.group(1) if m else "my_agent_capability_probe"
                    probe_nonce = m.group(2) if m else ""
                    probe_args: dict[str, Any] = {"nonce": probe_nonce}
                    marker = "Pass these exact arguments: "
                    if marker in last_user:
                        after = last_user.split(marker, 1)[1]
                        end_idx = after.find(". Do not answer")
                        raw_json = after[:end_idx] if end_idx != -1 else after
                        parsed_args = json.loads(raw_json)
                        if isinstance(parsed_args, dict):
                            probe_args = parsed_args
                    self._send_named_tool_call(
                        f"probe_{probe_nonce}",
                        probe_name,
                        probe_args,
                        is_stream,
                    )
                    return

                is_slow = "MODE_SLOW_20S" in last_user
                is_stream_20s = "MODE_STREAM_20S" in last_user
                is_tool_sleep15 = "MODE_TOOL_SLEEP15" in last_user

                now = time.time()
                with outer._lock:
                    if tag and tag not in outer.entered_tags:
                        outer.entered_tags[tag] = now
                    if is_slow and tag:
                        outer.active_slow_tags.add(tag)
                    if is_tool_sleep15 and has_tool_result and tag:
                        outer.tool_result_received_tags[tag] = now
                        tool_msgs = [
                            str(m.get("content") or "")
                            for m in messages
                            if isinstance(m, dict) and m.get("role") == "tool"
                        ]
                        outer.tool_result_contents[tag] = " | ".join(tool_msgs)
                    outer._cond.notify_all()

                try:
                    if is_tool_sleep15 and not has_tool_result:
                        self._send_named_tool_call(
                            f"call_sleep15_{tag}",
                            "run_command",
                            {"command": "sleep 15"},
                            is_stream,
                        )
                        with outer._lock:
                            if tag:
                                outer.tool_call_sent_tags[tag] = time.time()
                            outer._cond.notify_all()
                        return

                    if is_stream_20s:
                        self._send_streaming_20s(tag, is_stream)
                        with outer._lock:
                            if tag:
                                outer.stream_finished_tags[tag] = time.time()
                            outer._cond.notify_all()
                        return

                    if is_slow:
                        outer._stop_event.wait(timeout=20.0)

                    self._send_text(tag, f"G177_REPLY[{tag}]", is_stream)
                finally:
                    if is_slow and tag:
                        with outer._lock:
                            outer.active_slow_tags.discard(tag)
                            outer._cond.notify_all()

            def _send_text(self, tag: str, text: str, is_stream: bool) -> None:
                if is_stream:
                    chunks = [
                        {
                            "id": f"g177-{tag or 'msg'}",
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
                            "id": f"g177-{tag or 'msg'}",
                            "object": "chat.completion.chunk",
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                        },
                    ]
                    body = (
                        "".join(
                            f"data: {json.dumps(c, ensure_ascii=False)}\n\n" for c in chunks
                        )
                        + "data: [DONE]\n\n"
                    ).encode("utf-8")
                    mime = "text/event-stream"
                else:
                    body = json.dumps(
                        {
                            "id": f"g177-{tag or 'msg'}",
                            "object": "chat.completion",
                            "choices": [
                                {
                                    "index": 0,
                                    "message": {"role": "assistant", "content": text},
                                    "finish_reason": "stop",
                                }
                            ],
                            "usage": {
                                "prompt_tokens": 12,
                                "completion_tokens": 8,
                                "total_tokens": 20,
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

            def _send_streaming_20s(self, tag: str, is_stream: bool) -> None:
                if not is_stream:
                    outer._stop_event.wait(timeout=20.0)
                    self._send_text(tag, f"G177_STREAM_REPLY[{tag}]", False)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                    for idx in range(100):
                        if outer._stop_event.is_set():
                            break
                        piece = f"片{idx:02d} " if idx > 0 else f"G177_STREAM[{tag}] 片00 "
                        delta: dict[str, Any] = {"content": piece}
                        if idx == 0:
                            delta["role"] = "assistant"
                        chunk = {
                            "id": f"g177-stream-{tag}",
                            "object": "chat.completion.chunk",
                            "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
                        }
                        self.wfile.write(
                            f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode()
                        )
                        self.wfile.flush()
                        if idx < 99:
                            outer._stop_event.wait(timeout=0.2)
                    end_chunk = {
                        "id": f"g177-stream-{tag}",
                        "object": "chat.completion.chunk",
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                    }
                    self.wfile.write(
                        (
                            f"data: {json.dumps(end_chunk, ensure_ascii=False)}\n\n"
                            "data: [DONE]\n\n"
                        ).encode()
                    )
                    self.wfile.flush()

            def _send_named_tool_call(
                self, call_id: str, tool_name: str, arguments: dict[str, Any], is_stream: bool
            ) -> None:
                tool_call_obj = {
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": tool_name,
                        "arguments": json.dumps(arguments, ensure_ascii=False),
                    },
                }
                if is_stream:
                    chunks = [
                        {
                            "id": f"g177-tool-{call_id}",
                            "object": "chat.completion.chunk",
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {
                                        "role": "assistant",
                                        "content": "",
                                        "tool_calls": [{"index": 0, **tool_call_obj}],
                                    },
                                    "finish_reason": None,
                                }
                            ],
                        },
                        {
                            "id": f"g177-tool-{call_id}",
                            "object": "chat.completion.chunk",
                            "choices": [
                                {"index": 0, "delta": {}, "finish_reason": "tool_calls"}
                            ],
                        },
                    ]
                    body = (
                        "".join(
                            f"data: {json.dumps(c, ensure_ascii=False)}\n\n" for c in chunks
                        )
                        + "data: [DONE]\n\n"
                    ).encode("utf-8")
                    mime = "text/event-stream"
                else:
                    body = json.dumps(
                        {
                            "id": f"g177-tool-{call_id}",
                            "object": "chat.completion",
                            "choices": [
                                {
                                    "index": 0,
                                    "message": {
                                        "role": "assistant",
                                        "content": "",
                                        "tool_calls": [tool_call_obj],
                                    },
                                    "finish_reason": "tool_calls",
                                }
                            ],
                            "usage": {
                                "prompt_tokens": 12,
                                "completion_tokens": 10,
                                "total_tokens": 22,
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
        self._stop_event.set()
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None


# ---------------------------------------------------------------------------
# Gateway 子进程驱动器
# ---------------------------------------------------------------------------
def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@dataclass(frozen=True)
class FeishuUser:
    user_id: str
    conversation_id: str
    channel: str = "feishu"


@dataclass
class G177GatewayProcess:
    tmp_path: Path
    mock_llm: G177MockLLMServer
    enable_tools: bool = True
    port: int = field(default_factory=_free_port)
    process: subprocess.Popen | None = None
    _log_handle: Any = None
    _bwrap_shim_dir: Path | None = None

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
        return self.tmp_path / "g177_stats.jsonl"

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
                    "model_name: g177-mock-model",
                    f"api_base: {self.mock_llm.api_base}",
                    "api_key: g177-test-key",
                    "model_context_window_tokens: 96000",
                    "enable_self_learning: false",
                    "enable_plugins: false",
                    "business_spaces_enabled: false",
                    f"enable_tools: {'true' if self.enable_tools else 'false'}",
                    "tool_shell_timeout: 60",
                    "tool_shell_demote_after_seconds: 60",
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
        if self.enable_tools and not probe_sandbox().ready:
            # /dev/shm 可能挂载为 noexec，bwrap 测试 shim 放在可执行的 /tmp 下，stop() 时清理
            exec_base = "/tmp" if Path("/tmp").is_dir() else None
            shim_dir = Path(tempfile.mkdtemp(prefix="g177_bwrap_", dir=exec_base))
            self._bwrap_shim_dir = shim_dir
            bwrap_bin = shim_dir / "bwrap"
            bwrap_bin.write_text(_CONTAINER_BWRAP_SHIM, encoding="utf-8")
            bwrap_bin.chmod(0o755)
            env["PATH"] = f"{shim_dir}{os.pathsep}{env.get('PATH', '')}"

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
        env["G177_WATCH_ROOT"] = str(self.agent_home)
        env["G177_STATS_FILE"] = str(self.stats_file)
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

    def _wait_ready(self, *, timeout: float = 90.0) -> None:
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
                raise AssertionError(
                    f"Gateway 提前退出 (code={self.process.returncode})\n{tail}"
                )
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
        if self._bwrap_shim_dir is not None:
            shutil.rmtree(self._bwrap_shim_dir, ignore_errors=True)
            self._bwrap_shim_dir = None

    def _headers(self, user: FeishuUser) -> dict[str, str]:
        return {
            "X-Gateway-Token": load_local_client_credential(self.agent_home),
            "X-User-Id": user.user_id,
            "X-Channel": user.channel,
            "Content-Type": "application/json",
        }

    def http_json(
        self,
        method: str,
        path: str,
        user: FeishuUser,
        body: dict[str, Any] | None = None,
        *,
        timeout: float = 15.0,
    ) -> tuple[int, dict[str, Any]]:
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=data,
            headers=self._headers(user),
            method=method,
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

    def configure_user_model(self, user: FeishuUser) -> None:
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
                    "model_name": "g177-mock-model",
                    "api_base": self.mock_llm.api_base,
                    "api_key": "g177-test-key",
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

    def configure_user_auto_permission(self, user: FeishuUser) -> None:
        st, body = self.http_json(
            "POST",
            "/client/permissions",
            user,
            {
                "operation": "set",
                "conversation_id": user.conversation_id,
                "mode": "auto",
            },
        )
        assert st == 200 and body.get("ok") is True, f"set auto permission failed: {st} {body}"

    def ask(self, user: FeishuUser, goal: str, tag: str) -> str:
        payload: dict[str, Any] = {
            "goal": goal,
            "conversation_id": user.conversation_id,
            "metadata": {"message_id": f"msg-{tag}"},
        }
        st, body = self.http_json("POST", "/ask", user, payload)
        assert st in (200, 202), f"POST /ask failed: {st} {body}"
        req_id = str(body.get("request_id") or "").strip()
        assert req_id, f"missing request_id: {body}"
        return req_id

    def poll_result(
        self, user: FeishuUser, request_id: str, *, timeout: float = 90.0
    ) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        last_st = 0
        last_body: dict[str, Any] = {}
        while time.monotonic() < deadline:
            st, body = self.http_json("GET", f"/result/{request_id}", user, timeout=10.0)
            last_st, last_body = st, body
            if st == 200 and str(body.get("status") or "") in TERMINAL_STATUSES:
                return body
            time.sleep(0.15)
        raise AssertionError(
            f"request_id={request_id} 超时未终态; last HTTP {last_st}: {last_body}"
        )

    def warmup_user(self, user: FeishuUser, tag: str, *, auto_permission: bool = False) -> None:
        self.configure_user_model(user)
        if auto_permission:
            self.configure_user_auto_permission(user)
        rid = self.ask(user, f"预热消息 {tag}", tag)
        res = self.poll_result(user, rid, timeout=90.0)
        assert res.get("ok") is True and res.get("status") == "done", res
        owner_home = self.agent_home / "owners" / "providers" / "feishu" / "users" / user.user_id
        assert owner_home.is_dir(), f"feishu owner home missing: {owner_home}"


def parse_stats_window(
    stats_file: Path, win_start: float, win_end: float
) -> dict[str, Any]:
    if not stats_file.exists():
        return {
            "buckets": 0,
            "covered_seconds": 0.0,
            "total_calls": 0,
            "calls_per_sec": 0.0,
            "by_func_per_sec": {},
            "top_5_sites": [],
        }
    total_calls = 0
    covered_seconds = 0.0
    buckets = 0
    by_func: collections.Counter[str] = collections.Counter()
    by_site: collections.Counter[str] = collections.Counter()

    for line in stats_file.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        rec = json.loads(line)
        ts_start = float(rec["ts_start"])
        ts_end = float(rec["ts_end"])
        if ts_start >= win_start and ts_end <= win_end:
            buckets += 1
            covered_seconds += float(rec["dur"])
            total_calls += int(rec["total"])
            for k, v in rec.get("by_func", {}).items():
                by_func[k] += int(v)
            for k, v in rec.get("by_site", {}).items():
                by_site[k] += int(v)

    denom = covered_seconds if covered_seconds > 0 else max(0.001, win_end - win_start)
    top_5 = [
        {"key": key, "calls_per_sec": round(count / denom, 3)}
        for key, count in by_site.most_common(5)
    ]
    return {
        "buckets": buckets,
        "covered_seconds": round(covered_seconds, 3),
        "total_calls": total_calls,
        "calls_per_sec": round(total_calls / denom, 3),
        "by_func_per_sec": {k: round(v / denom, 3) for k, v in by_func.most_common()},
        "top_5_sites": top_5,
    }


def measure_window(gw: G177GatewayProcess, wait_fn: Callable[[], None]) -> dict[str, Any]:
    rt_before = snapshot_db_group(gw.agent_home, "runtime.db")
    gw_before = snapshot_db_group(gw.agent_home, "gateway_state.sqlite3")
    win_start = time.time()
    wait_fn()
    win_end = time.time()
    rt_after = snapshot_db_group(gw.agent_home, "runtime.db")
    gw_after = snapshot_db_group(gw.agent_home, "gateway_state.sqlite3")

    time.sleep(1.2)
    wall_dur = max(0.001, win_end - win_start)
    rt_commits, rt_pages = diff_db_group(rt_before, rt_after)
    gw_commits, gw_pages = diff_db_group(gw_before, gw_after)
    stats = parse_stats_window(gw.stats_file, win_start, win_end)
    return {
        "wall_s": round(wall_dur, 3),
        "rt_c_ps": round(rt_commits / wall_dur, 3),
        "rt_p_ps": round(rt_pages / wall_dur, 3),
        "gw_c_ps": round(gw_commits / wall_dur, 3),
        "gw_p_ps": round(gw_pages / wall_dur, 3),
        **stats,
    }


def _assert_budget(scenario: str, data: dict[str, Any], *, min_wall_s: float) -> None:
    baseline = MEASURED_BASELINES[scenario]
    ceiling = round(baseline * BUDGET_HEADROOM, 2)
    assert data["wall_s"] >= min_wall_s, f"{scenario} 观测窗口过短: {data}"
    assert data["buckets"] >= 10, f"{scenario} 采样桶数不足: {data}"
    assert data["calls_per_sec"] <= ceiling, (
        f"{scenario} 每秒文件调用超上限: measured={data['calls_per_sec']}/s > "
        f"ceiling={ceiling}/s (baseline={baseline}/s * {BUDGET_HEADROOM}); "
        f"top5={data['top_5_sites']}"
    )


# ---------------------------------------------------------------------------
# 5 条独立上限测试（每条独立启动 Gateway 与假模型，不依赖其它测试）
# ---------------------------------------------------------------------------
def test_g177_idle_60s_os_calls_budget(tmp_path: Path) -> None:
    mock_llm = G177MockLLMServer()
    mock_llm.start()
    gw = G177GatewayProcess(tmp_path=tmp_path, mock_llm=mock_llm, enable_tools=True)
    try:
        gw.start()
        u1 = FeishuUser("feishu_u1", "conv_idle_u1")
        gw.warmup_user(u1, "TAG_WARMUP_IDLE")
        time.sleep(3.0)
        data = measure_window(gw, lambda: time.sleep(60.0))
    finally:
        gw.stop()
        mock_llm.close()
    _assert_budget("idle_60s", data, min_wall_s=59.0)


def test_g177_slow_think_20s_os_calls_budget(tmp_path: Path) -> None:
    mock_llm = G177MockLLMServer()
    mock_llm.start()
    gw = G177GatewayProcess(tmp_path=tmp_path, mock_llm=mock_llm, enable_tools=True)
    try:
        gw.start()
        u1 = FeishuUser("feishu_u1", "conv_slow_u1")
        gw.warmup_user(u1, "TAG_WARMUP_SLOW")
        time.sleep(3.0)
        tag = "TAG_SLOW20"
        rid = gw.ask(u1, f"MODE_SLOW_20S 慢思考测试 {tag}", tag)
        mock_llm.wait_for_entered(tag, timeout=90.0)
        time.sleep(0.4)
        data = measure_window(gw, lambda: time.sleep(18.5))
        res = gw.poll_result(u1, rid, timeout=90.0)
        assert res.get("ok") is True and res.get("status") == "done", res
    finally:
        gw.stop()
        mock_llm.close()
    _assert_budget("slow_think_20s", data, min_wall_s=18.0)


def test_g177_stream_20s_os_calls_budget(tmp_path: Path) -> None:
    mock_llm = G177MockLLMServer()
    mock_llm.start()
    gw = G177GatewayProcess(tmp_path=tmp_path, mock_llm=mock_llm, enable_tools=True)
    try:
        gw.start()
        u1 = FeishuUser("feishu_u1", "conv_stream_u1")
        gw.warmup_user(u1, "TAG_WARMUP_STREAM")
        time.sleep(3.0)
        tag = "TAG_STREAM20"
        rid = gw.ask(u1, f"MODE_STREAM_20S 流式输出测试 {tag}", tag)
        mock_llm.wait_for_entered(tag, timeout=90.0)
        data = measure_window(
            gw, lambda: mock_llm.wait_for_stream_finished(tag, timeout=90.0)
        )
        res = gw.poll_result(u1, rid, timeout=90.0)
        assert res.get("ok") is True and res.get("status") == "done", res
    finally:
        gw.stop()
        mock_llm.close()
    _assert_budget("stream_20s", data, min_wall_s=18.0)


def test_g177_tool_sleep_15s_os_calls_budget(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    # bwrap 使用 --dev /dev 重建设备树，owner_home 不能放在 /dev/shm 下，本条使用独立临时目录。
    work_dir = tmp_path_factory.mktemp("g177_tool_sleep")
    mock_llm = G177MockLLMServer()
    mock_llm.start()
    gw = G177GatewayProcess(tmp_path=work_dir, mock_llm=mock_llm, enable_tools=True)
    try:
        gw.start()
        u1 = FeishuUser("feishu_u1", "conv_tool_u1")
        gw.warmup_user(u1, "TAG_WARMUP_TOOL", auto_permission=True)
        time.sleep(3.0)
        tag = "TAG_TOOL15"
        rid = gw.ask(u1, f"MODE_TOOL_SLEEP15 工具执行测试 {tag}", tag)
        mock_llm.wait_for_tool_call_sent(tag, timeout=90.0)
        time.sleep(0.4)
        data = measure_window(
            gw, lambda: mock_llm.wait_for_tool_result_received(tag, timeout=90.0)
        )
        tool_out = mock_llm.tool_result_contents.get(tag, "")
        res = gw.poll_result(u1, rid, timeout=90.0)
        assert res.get("ok") is True and res.get("status") == "done", res
    finally:
        gw.stop()
        mock_llm.close()
    err_lines = [ln for ln in tool_out.splitlines() if "SANDBOX" in ln or "ERROR" in ln or "error" in ln]
    assert data["wall_s"] >= 13.0, f"err={err_lines[:2]!r} wall_s={data['wall_s']}"
    _assert_budget("tool_sleep_15s", data, min_wall_s=13.0)


def test_g177_concurrent_3x20s_os_calls_budget(tmp_path: Path) -> None:
    mock_llm = G177MockLLMServer()
    mock_llm.start()
    gw = G177GatewayProcess(tmp_path=tmp_path, mock_llm=mock_llm, enable_tools=True)
    try:
        gw.start()
        users = [
            FeishuUser("feishu_u1", "conv_conc_u1"),
            FeishuUser("feishu_u2", "conv_conc_u2"),
            FeishuUser("feishu_u3", "conv_conc_u3"),
        ]
        for idx, user in enumerate(users, start=1):
            gw.warmup_user(user, f"TAG_WARMUP_CONC_{idx}")
        time.sleep(2.0)
        tags = ["TAG_CONC_1", "TAG_CONC_2", "TAG_CONC_3"]
        rids = [
            gw.ask(u, f"MODE_SLOW_20S 并发测试 {t}", t)
            for u, t in zip(users, tags, strict=True)
        ]
        mock_llm.wait_for_all_active_slow(tags, timeout=90.0)
        time.sleep(0.4)
        data = measure_window(gw, lambda: time.sleep(17.5))
        for u, rid in zip(users, rids, strict=True):
            res = gw.poll_result(u, rid, timeout=90.0)
            assert res.get("ok") is True and res.get("status") == "done", res
    finally:
        gw.stop()
        mock_llm.close()
    _assert_budget("concurrent_3x20s", data, min_wall_s=17.0)
