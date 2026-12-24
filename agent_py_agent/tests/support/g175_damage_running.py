"""G175 运行中损坏演练（真实 Gateway 子进程）共享夹具与核对器。

只服务 test_fc_g175_*.py，不修改产品代码，不切回旧文件布局。
"""

from __future__ import annotations

import collections
import contextlib
import json
import os
import re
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
from agent_py_agent.agent.gateway_parts.paths import GatewayPaths, gateway_paths_from_root
from agent_py_agent.agent.local_storage.store import LocalStore
from agent_py_agent.agent.scheduler.due_index import SchedulerDueIndex
from agent_py_agent.agent.scheduler.repository import (
    SchedulerJobCreateRequest,
    SchedulerRepository,
)
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.agent.user_space.runtime_paths import runtime_paths_for_agent
from agent_py_agent.tests.support.ci_authenticated_gateway import authenticated_headers

TERMINAL_STATUSES = frozenset({"done", "failed", "cancelled", "interrupted", "work_pending"})
_LOG_TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?\s*")
_LOG_VOLATILE_RE = re.compile(
    r"(?:req_[a-zA-Z0-9_-]+|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|\b\d{10,}\b)"
)
_ERROR_LINE_RE = re.compile(
    r"(?:\bERROR\b|\bCRITICAL\b|Traceback|OperationalError|DatabaseError|Corrupt|malformed|disk I/O|locked)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class G175User:
    name: str
    user_id: str
    channel: str
    conversation_id: str
    owner: OwnerIdentity


def default_three_users(prefix: str) -> tuple[G175User, G175User, G175User]:
    """甲（飞书）、乙（飞书）、丙（本机）。"""
    return (
        G175User(
            name="jia",
            user_id="feishu_jia",
            channel="feishu",
            conversation_id=f"{prefix}-conv-jia",
            owner=OwnerIdentity(provider="feishu", owner_kind="user", owner_id="feishu_jia"),
        ),
        G175User(
            name="yi",
            user_id="feishu_yi",
            channel="feishu",
            conversation_id=f"{prefix}-conv-yi",
            owner=OwnerIdentity(provider="feishu", owner_kind="user", owner_id="feishu_yi"),
        ),
        G175User(
            name="bing",
            user_id="local-agent",
            channel="chat",
            conversation_id=f"{prefix}-conv-bing",
            owner=OwnerIdentity.local_main(),
        ),
    )


@dataclass
class AskRecord:
    user: G175User
    request_id: str
    goal: str
    token: str
    elapsed_seconds: float
    result: dict[str, Any]


def _extract_token(text: str) -> str:
    for part in text.split():
        if part.startswith("TOK_"):
            return part.strip(".,;:!?[]()")
    return ""


class G175MockLLMServer:
    """本地回环 OpenAI 兼容假模型：快速回显并带上 usage 字段。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.calls: list[dict[str, Any]] = []
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def api_base(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{self._server.server_port}/v1"

    def has_prompt_token(self, token: str) -> bool:
        with self._lock:
            return any(token in item["prompt"] for item in self.calls)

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
                reply = f"G175_REPLY[{tag}]" if tag else f"G175_REPLY[{last_user[:32]}]"
                if payload.get("stream"):
                    chunks = [
                        {
                            "id": f"g175-{tag or 'msg'}",
                            "object": "chat.completion.chunk",
                            "choices": [
                                {"index": 0, "delta": {"role": "assistant", "content": reply}, "finish_reason": None}
                            ],
                        },
                        {
                            "id": f"g175-{tag or 'msg'}",
                            "object": "chat.completion.chunk",
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                            "usage": {"prompt_tokens": 15, "completion_tokens": 9, "total_tokens": 24},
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
                            "id": f"g175-{tag or 'msg'}",
                            "object": "chat.completion",
                            "choices": [
                                {
                                    "index": 0,
                                    "message": {"role": "assistant", "content": reply},
                                    "finish_reason": "stop",
                                }
                            ],
                            "usage": {"prompt_tokens": 15, "completion_tokens": 9, "total_tokens": 24},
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


def _wait_until(predicate, *, timeout: float = 60.0, interval: float = 0.05, desc: str = "condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        val = predicate()
        if val:
            return val
        time.sleep(interval)
    raise AssertionError(f"等待 {timeout}s 后未满足条件：{desc}")


def check_log_no_error_spam(log_text: str, *, max_repeats: int = 10) -> dict[str, int]:
    """核对同一条错误日志在一次演练窗口（<=60s）内未超过 max_repeats 次。"""
    counts: collections.Counter[str] = collections.Counter()
    for raw_line in log_text.splitlines():
        line = raw_line.strip()
        if not line or not _ERROR_LINE_RE.search(line):
            continue
        norm = _LOG_TIMESTAMP_RE.sub("", line)
        norm = _LOG_VOLATILE_RE.sub("<ID>", norm)
        counts[norm] += 1
    offenders = {msg: cnt for msg, cnt in counts.items() if cnt > max_repeats}
    assert not offenders, f"日志重复刷同一错误超过 {max_repeats} 次: {offenders}"
    return dict(counts)


@dataclass
class G175GatewayHarness:
    tmp_path: Path
    scenario: str
    mock_llm: G175MockLLMServer
    users: tuple[G175User, G175User, G175User]
    port: int = field(default_factory=_free_port)
    process: subprocess.Popen | None = None
    _log_handle: Any = None
    run_index: int = 0
    baseline_records: list[AskRecord] = field(default_factory=list)
    baseline_latency: dict[str, list[float]] = field(default_factory=lambda: {"jia": [], "yi": [], "bing": []})
    monitor_job_id: str = ""
    monitor_token: str = ""

    @property
    def jia(self) -> G175User:
        return self.users[0]

    @property
    def yi(self) -> G175User:
        return self.users[1]

    @property
    def bing(self) -> G175User:
        return self.users[2]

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

    def owner_home_dir(self, user: G175User) -> Path:
        return resolve_owner_home(self.agent_home, user.owner).home_dir

    def owner_runtime_db(self, user: G175User) -> Path:
        return self.owner_home_dir(user) / "runtime.db"

    def owner_local_db(self, user: G175User) -> Path:
        main_home = home_paths(self.agent_home)
        owner_home = resolve_owner_home(self.agent_home, user.owner)
        scoped_home = home_paths_with_owner(main_home, owner_home)
        rpaths = runtime_paths_for_agent(None, owner_home.home_dir, scoped_home)
        return Path(rpaths["local_store_path"])

    def gateway_paths(self) -> GatewayPaths:
        main_home = home_paths(self.agent_home)
        main_owner_home = resolve_owner_home(self.agent_home, OwnerIdentity.local_main())
        gw_root = runtime_paths_for_agent(None, main_owner_home.home_dir, main_home)["gateway_workspace"]
        return gateway_paths_from_root(gw_root)

    def gateway_state_db(self) -> Path:
        return self.gateway_paths().root / "gateway_state.sqlite3"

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
                    "model_name: g175-mock-model",
                    f"api_base: {self.mock_llm.api_base}",
                    "api_key: g175-test-key",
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

        log_path = self.current_log_path
        self._log_handle = log_path.open("wb")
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

    def configure_models_for_users(self) -> None:
        for user in self.users:
            profile_id = str(uuid.uuid4())
            status_add, body_add = self._http_json(
                "POST",
                "/client/models",
                user,
                {
                    "operation": "add",
                    "conversation_id": user.conversation_id,
                    "profile_id": profile_id,
                    "profile": {
                        "model_backend": "openai_compatible",
                        "model_name": "g175-mock-model",
                        "api_base": self.mock_llm.api_base,
                        "api_key": "g175-test-key",
                        "model_context_window_tokens": 96000,
                    },
                },
                timeout=10.0,
            )
            assert status_add == 200 and body_add.get("ok") is True, (
                f"用户 {user.name} 添加模型配置失败: {status_add} {body_add}"
            )
            status_def, body_def = self._http_json(
                "POST",
                "/client/models",
                user,
                {
                    "operation": "set_default",
                    "profile_id": profile_id,
                },
                timeout=10.0,
            )
            assert status_def == 200 and body_def.get("ok") is True, (
                f"用户 {user.name} 设置默认模型失败: {status_def} {body_def}"
            )
            status_sel, body_sel = self._http_json(
                "POST",
                "/client/models",
                user,
                {
                    "operation": "select",
                    "conversation_id": user.conversation_id,
                    "profile_id": profile_id,
                },
                timeout=10.0,
            )
            assert status_sel == 200 and body_sel.get("ok") is True, (
                f"用户 {user.name} 选择模型配置失败: {status_sel} {body_sel}"
            )

    def get_status(self, *, timeout: float = 5.0) -> dict[str, Any]:
        with urllib.request.urlopen(f"{self.base_url}/status", timeout=timeout) as resp:
            assert resp.status == 200, f"/status HTTP {resp.status}"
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
                    f"Gateway 子进程提前退出 (code={self.process.returncode})\n--- log tail ---\n{tail}"
                )
            try:
                data = self.get_status(timeout=1.0)
                if data.get("status") == "running" and data.get("pid") == pid:
                    return data
            except OSError:
                return None
            return None

        _wait_until(_check, timeout=timeout, interval=0.05, desc=f"gateway pid={pid} /status running")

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

    def _headers(self, user: G175User) -> dict[str, str]:
        headers = authenticated_headers(self.agent_home, user=user.user_id, channel=user.channel)
        headers["Content-Type"] = "application/json"
        return headers

    def _http_json(
        self,
        method: str,
        path: str,
        user: G175User,
        body: dict[str, Any] | None = None,
        *,
        timeout: float = 15.0,
    ) -> tuple[int, dict[str, Any]]:
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(f"{self.base_url}{path}", data=data, headers=self._headers(user), method=method)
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

    def ask_raw(
        self,
        user: G175User,
        goal: str,
        token: str,
        *,
        timeout: float = 60.0,
        message_id: str | None = None,
    ) -> tuple[int, dict[str, Any], float]:
        """发问并在 timeout 内等到终态（或直接收到 HTTP 错误），返回 (http_status, body, elapsed)。"""
        started = time.monotonic()
        payload: dict[str, Any] = {
            "goal": goal,
            "conversation_id": user.conversation_id,
            "metadata": {"message_id": message_id or f"msg-{token}-{uuid.uuid4().hex[:6]}"},
        }
        if user.channel == "chat":
            payload["workspace"] = {"cwd": str(self.workspace_dir), "roots": [str(self.workspace_dir)]}
        status, reply = self._http_json("POST", "/ask", user, payload, timeout=min(timeout, 20.0))
        if status not in (200, 202):
            return status, reply, time.monotonic() - started
        request_id = str(reply.get("request_id") or "").strip()
        if not request_id:
            return status, reply, time.monotonic() - started
        deadline = started + timeout
        last_status = status
        last_body: dict[str, Any] = reply
        while time.monotonic() < deadline:
            p_status, p_body = self._http_json("GET", f"/result/{request_id}", user, timeout=10.0)
            last_status, last_body = p_status, p_body
            if p_status == 200 and str(p_body.get("status") or "") in TERMINAL_STATUSES:
                return p_status, p_body, time.monotonic() - started
            if p_status >= 400 and p_status != 404:
                return p_status, p_body, time.monotonic() - started
            time.sleep(0.1)
        raise AssertionError(
            f"用户 {user.name} request_id={request_id} 在 {timeout}s 内未到达终态；"
            f"最后 HTTP {last_status}: {last_body}"
        )

    def ask_expect_done(self, user: G175User, goal: str, token: str, *, timeout: float = 30.0) -> AskRecord:
        status, body, elapsed = self.ask_raw(user, goal, token, timeout=timeout)
        if not (status == 200 and body.get("ok") is True and body.get("status") == "done"):
            detail = (
                body.get("error_code")
                or body.get("error")
                or body.get("status_message")
                or body.get("message")
                or body.get("raw")
                or ""
            )
            raise AssertionError(
                f"期望 {user.name} 正常答复，实际 HTTP {status} status={body.get('status')} "
                f"detail={detail!r} msg={body.get('message')!r} body={body}"
            )
        assert f"G175_REPLY[{token}]" in str(body.get("response") or ""), (
            f"{user.name} 答复内容不匹配: {body!r}"
        )
        return AskRecord(
            user=user,
            request_id=str(body.get("request_id") or body.get("id") or ""),
            goal=goal,
            token=token,
            elapsed_seconds=elapsed,
            result=body,
        )

    def seed_two_questions_each(self) -> list[AskRecord]:
        """甲、乙、丙先各问 2 句并正常答完，记录基线耗时。"""
        records: list[AskRecord] = []
        for round_idx in (1, 2):
            for user in self.users:
                tok = f"TOK_{self.scenario}_BASE_{user.name.upper()}_{round_idx}"
                rec = self.ask_expect_done(user, f"基线第{round_idx}句 {tok}", tok)
                records.append(rec)
                self.baseline_records.append(rec)
                self.baseline_latency[user.name].append(rec.elapsed_seconds)
        return records

    def _jia_real_thread_id(self) -> str:
        from agent_py_agent.agent.conversation.store_layout import ConversationStorage
        from agent_py_agent.agent.conversation.store_threads import ThreadStore

        main_home = home_paths(self.agent_home)
        owner_home = resolve_owner_home(self.agent_home, self.jia.owner)
        scoped_home = home_paths_with_owner(main_home, owner_home)
        conv_root = runtime_paths_for_agent(None, owner_home.home_dir, scoped_home)["conversation_workspace"]
        threads = ThreadStore(ConversationStorage(conv_root, initialize=False))
        thread, error = threads.resolve_report(
            channel=self.jia.channel,
            channel_conversation_id=self.jia.conversation_id,
            channel_user_id=self.jia.user_id,
        )
        assert thread is not None and not error, (
            f"未能解析甲的规范 thread_id: thread={thread!r}, error={error!r}"
        )
        return str(thread.thread_id)

    def create_jia_monitor(self, *, delay_seconds: float = 1.5, thread_id: str | None = None) -> str:
        """为甲建立一个到期监控任务，用来验证库修好重启后继续按时跑。"""
        main_home = home_paths(self.agent_home)
        owner_home = resolve_owner_home(self.agent_home, self.jia.owner)
        repo = SchedulerRepository(
            owner_home.scheduler_dir,
            owner_provider=self.jia.owner.provider,
            owner_kind=self.jia.owner.owner_kind,
            owner_id=owner_home.owner_id,
            due_owner_id=self.jia.owner.owner_id,
            default_timezone="UTC",
            due_index=SchedulerDueIndex(main_home.global_index_dir / "scheduler_due.sqlite3"),
        )
        self.monitor_token = f"TOK_{self.scenario}_JIA_MON"
        now = time.time()
        resolved_thread = thread_id or self._jia_real_thread_id()
        req = SchedulerJobCreateRequest(
            name=f"g175-monitor-{self.scenario}",
            prompt=f"定时监控巡检 {self.monitor_token}",
            schedule={
                "kind": "every",
                "every_seconds": 60,
                "anchor_at": now + delay_seconds,
                "timezone": "UTC",
            },
            thread_id=resolved_thread,
            delivery={"mode": "none"},
            now=now,
            source_request_id=f"g175-mon-{self.scenario}",
        )
        job, _ = repo.create_job(req)
        self.monitor_job_id = str(job["job_id"])
        return self.monitor_job_id

    def verify_jia_monitor_runs(self, *, timeout: float = 45.0) -> dict[str, Any]:
        """验证甲的监控在库修好后按时跑出记录。"""
        assert self.monitor_job_id, "未先调用 create_jia_monitor"
        main_home = home_paths(self.agent_home)
        owner_home = resolve_owner_home(self.agent_home, self.jia.owner)
        last_diag: dict[str, Any] = {}

        def _done():
            repo = SchedulerRepository(
                owner_home.scheduler_dir,
                owner_provider=self.jia.owner.provider,
                owner_kind=self.jia.owner.owner_kind,
                owner_id=owner_home.owner_id,
                due_owner_id=self.jia.owner.owner_id,
                default_timezone="UTC",
                due_index=SchedulerDueIndex(main_home.global_index_dir / "scheduler_due.sqlite3"),
            )
            history, errors = repo.history(job_id=self.monitor_job_id, limit=5)
            job = repo.get_job(self.monitor_job_id)
            last_diag["runs"] = [
                (r.get("status"), r.get("error_code"), str(r.get("error_message") or "")[:80]) for r in history
            ]
            last_diag["errors"] = errors
            last_diag["next_run_at"] = job.get("next_run_at") if isinstance(job, dict) else None
            last_diag["now"] = round(time.time(), 2)
            for row in history:
                if row.get("status") == "done":
                    return row
            return None

        try:
            return _wait_until(_done, timeout=timeout, interval=0.25, desc=f"甲的监控 {self.monitor_job_id} 按时跑完")
        except AssertionError as exc:
            raise AssertionError(f"{exc} diag={last_diag}") from exc

    def verify_post_damage_while_running(self, *, log_offset: int) -> dict[str, Any]:
        """核对损坏后（网关仍运行）：乙丙各 3 句正常且<=2倍耗时、/status 正常、甲 60s 内自愈或清楚原因、日志不刷屏。"""
        assert self.process is not None and self.process.poll() is None, "损坏后网关进程意外退出"
        status_before = self.get_status()
        assert status_before.get("status") == "running", f"/status 异常: {status_before}"

        # 乙和丙每人再问 3 句
        other_elapsed: dict[str, list[float]] = {"yi": [], "bing": []}
        for round_idx in (1, 2, 3):
            for user in (self.yi, self.bing):
                tok = f"TOK_{self.scenario}_POST_{user.name.upper()}_{round_idx}"
                rec = self.ask_expect_done(user, f"受损后正常问{round_idx} {tok}", tok, timeout=30.0)
                other_elapsed[user.name].append(rec.elapsed_seconds)
        for user in (self.yi, self.bing):
            avg_post = sum(other_elapsed[user.name]) / len(other_elapsed[user.name])
            base_max = max(self.baseline_latency[user.name])
            limit = max(base_max * 2.0, 2.0)
            assert avg_post <= limit, (
                f"{user.name} 受损后 3 句平均耗时 {avg_post:.2f}s 超过平时2倍上限 {limit:.2f}s"
                f"（基线={self.baseline_latency[user.name]}，受损后={other_elapsed[user.name]}）"
            )

        # /status 仍正常
        status_mid = self.get_status()
        assert status_mid.get("status") == "running", f"/status 异常: {status_mid}"

        # 甲再问一句：60 秒内要么自愈正常答，要么收到清楚原因
        jia_tok = f"TOK_{self.scenario}_JIA_DAMAGED"
        jia_http, jia_body, jia_elapsed = self.ask_raw(
            self.jia, f"损坏后甲发问 {jia_tok}", jia_tok, timeout=60.0
        )
        assert jia_elapsed <= 60.0, f"甲等待超过 60s: {jia_elapsed:.2f}s"
        assert self.process is not None and self.process.poll() is None, "甲发问后网关进程意外退出"

        if jia_http == 200 and jia_body.get("ok") is True and jia_body.get("status") == "done":
            assert f"G175_REPLY[{jia_tok}]" in str(jia_body.get("response") or ""), jia_body
            jia_outcome = "self_healed"
        else:
            reason = (
                jia_body.get("error_code")
                or jia_body.get("error")
                or jia_body.get("message")
                or jia_body.get("response")
                or jia_body.get("raw")
            )
            assert reason and str(reason).strip(), f"甲既未成功答复，又缺少清楚原因: HTTP {jia_http} {jia_body}"
            jia_outcome = f"clear_error(http={jia_http}, status={jia_body.get('status')}, reason={str(reason)[:120]})"

        # 日志不刷屏（同一错误 60 秒内不超过 10 次）
        if self._log_handle is not None:
            self._log_handle.flush()
        full_log = self.current_log_path.read_text(encoding="utf-8", errors="replace")
        segment_log = full_log[log_offset:]
        error_counts = check_log_no_error_spam(segment_log, max_repeats=10)

        return {
            "other_elapsed": other_elapsed,
            "jia_outcome": jia_outcome,
            "jia_elapsed": round(jia_elapsed, 2),
            "log_error_counts": error_counts,
        }

    def restart_and_verify_all_users(self, *, check_monitor: bool = True) -> dict[str, Any]:
        """重启网关后：3 人都能问话；盘点甲丢了什么、留下什么；验证甲的监控继续按时跑。"""
        self.stop_gracefully()
        self.start()

        # 3 个人都能正常问话
        for user in self.users:
            tok = f"TOK_{self.scenario}_RESTART_{user.name.upper()}"
            self.ask_expect_done(user, f"重启后新问 {tok}", tok, timeout=30.0)
        if check_monitor and not self.monitor_job_id:
            self.create_jia_monitor(delay_seconds=1.0)

        # 盘点甲丢了什么、留下什么
        jia_sessions_status, jia_sessions_body = self._http_json(
            "POST", "/client/history", self.jia, {"operation": "list", "limit": 50}
        )
        jia_turns_status, jia_turns_body = self._http_json(
            "POST",
            "/client/history",
            self.jia,
            {"conversation_id": self.jia.conversation_id, "limit": 100},
        )
        kept_tokens: list[str] = []
        if jia_turns_status == 200 and isinstance(jia_turns_body.get("turns"), list):
            for turn in jia_turns_body["turns"]:
                tok = _extract_token(str(turn.get("user_message") or ""))
                if tok:
                    kept_tokens.append(tok)

        base_jia_tokens = [r.token for r in self.baseline_records if r.user.name == "jia"]
        kept_base = [t for t in base_jia_tokens if t in kept_tokens]
        lost_base = [t for t in base_jia_tokens if t not in kept_tokens]

        search_hits = 0
        try:
            owner_home = self.owner_home_dir(self.jia)
            store = LocalStore(self.owner_local_db(self.jia), _managed_owner_root=owner_home)
            for tok in base_jia_tokens:
                if store.search(tok, limit=5):
                    search_hits += 1
        except (OSError, sqlite3.Error, ValueError):
            search_hits = -1

        monitor_row = self.verify_jia_monitor_runs(timeout=45.0) if check_monitor else None

        return {
            "jia_sessions_ok": jia_sessions_status == 200 and jia_sessions_body.get("ok") is True,
            "jia_kept_base_tokens": kept_base,
            "jia_lost_base_tokens": lost_base,
            "jia_search_hits": search_hits,
            "monitor_ran": monitor_row is not None,
        }


def current_log_size(harness: G175GatewayHarness) -> int:
    if harness._log_handle is not None:
        harness._log_handle.flush()
    return harness.current_log_path.stat().st_size if harness.current_log_path.exists() else 0


def corrupt_middle_pages(db_path: Path, *, page_size: int = 4096, num_pages: int = 4) -> int:
    """将数据库中间 num_pages 个页（避开第 0 页头，若文件太小则从第 1 页起）写成全 0。"""
    size = db_path.stat().st_size
    total_pages = size // page_size
    assert total_pages >= 2, f"{db_path} 仅有 {size} 字节，不足 2 页"
    pages_to_zero = min(num_pages, total_pages - 1)
    start_page = max(1, (total_pages - pages_to_zero) // 2)
    offset = start_page * page_size
    with db_path.open("r+b") as fh:
        fh.seek(offset)
        fh.write(b"\x00" * (pages_to_zero * page_size))
        fh.flush()
        os.fsync(fh.fileno())
    return pages_to_zero


def run_sqlite_sql(db_path: Path, sql: str, params: tuple[Any, ...] = ()) -> int:
    """从测试进程独立打开 SQLite 执行单条修改语句（模拟外部直接改坏某一行）。"""
    conn = sqlite3.connect(str(db_path), timeout=15.0)
    try:
        cur = conn.execute(sql, params)
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()
