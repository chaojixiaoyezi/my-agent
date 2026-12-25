"""G170 突然断电演练（真实 Gateway 子进程 + SIGKILL）共享夹具与核对器。

只服务 test_fc_g170_*.py，不修改产品代码，不切回旧文件布局。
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
from agent_py_agent.agent.gateway_parts.gateway_history_index import GatewayHistoryIndex
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.request_audit_records import (
    OutcomeQuery,
    request_outcome_records,
)
from agent_py_agent.agent.local_storage.store import LocalStore
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.agent.user_space.runtime_paths import runtime_paths_for_agent
from agent_py_agent.tests.support.ci_authenticated_gateway import authenticated_headers

TERMINAL_STATUSES = frozenset({"done", "failed", "cancelled", "interrupted", "work_pending"})
INTERRUPTED_OR_FAILED_STATUSES = frozenset({"failed", "cancelled", "interrupted"})


@dataclass(frozen=True)
class G170User:
    name: str
    user_id: str
    channel: str
    conversation_id: str
    owner: OwnerIdentity


def default_three_users(prefix: str) -> tuple[G170User, G170User, G170User]:
    return (
        G170User(
            name="alice",
            user_id="local-agent",
            channel="chat",
            conversation_id=f"{prefix}-conv-alice",
            owner=OwnerIdentity.local_main(),
        ),
        G170User(
            name="bob",
            user_id="feishu_bob",
            channel="feishu",
            conversation_id=f"{prefix}-conv-bob",
            owner=OwnerIdentity(provider="feishu", owner_kind="user", owner_id="feishu_bob"),
        ),
        G170User(
            name="carol",
            user_id="feishu_carol",
            channel="feishu",
            conversation_id=f"{prefix}-conv-carol",
            owner=OwnerIdentity(provider="feishu", owner_kind="user", owner_id="feishu_carol"),
        ),
    )


@dataclass
class AcceptedRecord:
    user: G170User
    request_id: str
    goal: str
    token: str
    answered_before_kill: bool = False
    reply_text: str = ""


class G170MockLLMServer:
    """本地回环 OpenAI 兼容假模型：支持慢速思考（睡 3 秒）和并发观测。"""

    def __init__(self, *, slow_seconds: float = 3.0) -> None:
        self.slow_seconds = slow_seconds
        self._lock = threading.Lock()
        self.calls: list[dict[str, Any]] = []
        self.active_slow: set[str] = set()
        self._entered_events: dict[str, threading.Event] = {}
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

    def wait_for_concurrent_slow(self, tokens: tuple[str, ...], *, timeout: float = 30.0) -> None:
        deadline = time.monotonic() + timeout
        with self._lock:
            while time.monotonic() < deadline:
                if all(any(tok in active for active in self.active_slow) for tok in tokens):
                    return
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    self._any_entered.wait(timeout=min(0.05, remaining))
        raise AssertionError(
            f"等待 {timeout}s 后未同时观察到 {tokens!r} 进入假模型；当前活跃={sorted(self.active_slow)}"
        )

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
                    if is_slow:
                        outer.active_slow.add(last_user)
                    outer._any_entered.notify_all()
                try:
                    if is_slow:
                        outer._stop_event.wait(timeout=outer.slow_seconds)
                    reply = f"G170_REPLY[{tag}]" if tag else f"G170_REPLY[{last_user[:32]}]"
                    if payload.get("stream"):
                        chunks = [
                            {
                                "id": f"g170-{tag or 'msg'}",
                                "object": "chat.completion.chunk",
                                "choices": [
                                    {"index": 0, "delta": {"role": "assistant", "content": reply}, "finish_reason": None}
                                ],
                            },
                            {
                                "id": f"g170-{tag or 'msg'}",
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
                                "id": f"g170-{tag or 'msg'}",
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
                finally:
                    if is_slow:
                        with outer._lock:
                            outer.active_slow.discard(last_user)
                            outer._any_entered.notify_all()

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


def _extract_token(text: str) -> str:
    for part in text.split():
        if part.startswith("TOK_"):
            return part.strip(".,;:!?[]()")
    return ""


_SITECUSTOMIZE_TEMPLATE = r'''
import json
import os
import time
from pathlib import Path

_MODE = os.environ.get("G170_HOOK_MODE", "").strip()
_MARKER = os.environ.get("G170_HOOK_MARKER", "").strip()
_READY = os.environ.get("G170_HOOK_READY_FILE", "").strip()


def _signal_and_pause():
    if _READY:
        target = Path(_READY)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".tmp")
        tmp.write_text(str(os.getpid()), encoding="utf-8")
        tmp.replace(target)
    time.sleep(120.0)


def _matches_payload(payload) -> bool:
    if not _MARKER or not isinstance(payload, dict):
        return False
    return _MARKER in json.dumps(payload, ensure_ascii=False, default=str)


if _MODE == "pre_claim" and _MARKER:
    from agent_py_agent.agent.gateway_parts import queue_service, request_worker

    _orig_claim = queue_service.claim_request

    def _wrapped_claim(paths, request_path, *, claim_mode="queue_worker", admission_snapshot=None):
        payload = admission_snapshot
        if not isinstance(payload, dict):
            report = queue_service.read_json_file_report(request_path, context="g170.hook.pre_claim")
            payload = report.payload
        if _matches_payload(payload):
            _signal_and_pause()
        return _orig_claim(paths, request_path, claim_mode=claim_mode, admission_snapshot=admission_snapshot)

    queue_service.claim_request = _wrapped_claim
    request_worker.claim_request = _wrapped_claim

elif _MODE in ("pre_commit", "post_commit") and _MARKER:
    from agent_py_agent.agent.gateway_parts import recovery

    _orig_commit = recovery._commit_gateway_terminal_request

    def _wrapped_commit(paths, path, target_dir, request_id, terminal_payload):
        matched = _matches_payload(terminal_payload)
        if _MODE == "pre_commit" and matched:
            _signal_and_pause()
        result = _orig_commit(paths, path, target_dir, request_id, terminal_payload)
        if _MODE == "post_commit" and matched:
            _signal_and_pause()
        return result

    recovery._commit_gateway_terminal_request = _wrapped_commit
'''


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


@dataclass
class G170GatewayHarness:
    tmp_path: Path
    scenario: str
    mock_llm: G170MockLLMServer
    users: tuple[G170User, G170User, G170User]
    port: int = field(default_factory=_free_port)
    process: subprocess.Popen | None = None
    _log_handle: Any = None
    run_index: int = 0
    accepted: list[AcceptedRecord] = field(default_factory=list)
    recovery_seconds: float | None = None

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
                    "model_name: g170-mock-model",
                    f"api_base: {self.mock_llm.api_base}",
                    "api_key: g170-test-key",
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

    def start(
        self,
        *,
        hook_mode: str = "",
        hook_marker: str = "",
        hook_ready_file: Path | None = None,
    ) -> None:
        self.prepare_config()
        self.run_index += 1
        repo_root = str(Path(agent_py_agent.__file__).resolve().parents[1])
        py_paths = [repo_root]
        if hook_mode:
            hook_dir = self.tmp_path / f"_hook_{self.run_index}"
            hook_dir.mkdir(parents=True, exist_ok=True)
            (hook_dir / "sitecustomize.py").write_text(_SITECUSTOMIZE_TEMPLATE, encoding="utf-8")
            py_paths.insert(0, str(hook_dir))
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
        if hook_mode:
            env["G170_HOOK_MODE"] = hook_mode
            env["G170_HOOK_MARKER"] = hook_marker
            if hook_ready_file is not None:
                env["G170_HOOK_READY_FILE"] = str(hook_ready_file)

        log_path = self.tmp_path / f"gateway_run_{self.run_index}.log"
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
                        "model_name": "g170-mock-model",
                        "api_base": self.mock_llm.api_base,
                        "api_key": "g170-test-key",
                        "model_context_window_tokens": 96000,
                    },
                },
                timeout=10.0,
            )
            assert status_add == 200 and body_add.get("ok") is True, (
                f"用户 {user.name} 添加模型配置失败: {status_add} {body_add}"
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

    def _wait_ready(self, *, timeout: float = 45.0) -> None:
        assert self.process is not None
        pid = self.process.pid

        def _check():
            assert self.process is not None
            if self.process.poll() is not None:
                log_path = self.tmp_path / f"gateway_run_{self.run_index}.log"
                tail = log_path.read_text(encoding="utf-8", errors="replace")[-3000:] if log_path.exists() else ""
                raise AssertionError(
                    f"Gateway 子进程提前退出 (code={self.process.returncode})\n--- log tail ---\n{tail}"
                )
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

        _wait_until(_check, timeout=timeout, interval=0.05, desc=f"gateway pid={pid} /status running")

    def kill_9(self) -> None:
        assert self.process is not None
        pid = self.process.pid
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)
        self.process.wait(timeout=10)
        with contextlib.suppress(ProcessLookupError):
            os.killpg(pid, signal.SIGKILL)
        self.process = None
        if self._log_handle is not None:
            self._log_handle.close()
            self._log_handle = None

    def stop_gracefully(self) -> None:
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

    def _headers(self, user: G170User) -> dict[str, str]:
        headers = authenticated_headers(self.agent_home, user=user.user_id, channel=user.channel)
        headers["Content-Type"] = "application/json"
        return headers

    def _http_json(
        self,
        method: str,
        path: str,
        user: G170User,
        body: dict[str, Any] | None = None,
        *,
        timeout: float = 10.0,
    ) -> tuple[int, dict[str, Any]]:
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(f"{self.base_url}{path}", data=data, headers=self._headers(user), method=method)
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

    def ask(self, user: G170User, goal: str, token: str, *, message_id: str | None = None) -> AcceptedRecord:
        payload: dict[str, Any] = {
            "goal": goal,
            "conversation_id": user.conversation_id,
            "metadata": {"message_id": message_id or f"msg-{token}"},
        }
        if user.channel == "chat":
            payload["workspace"] = {"cwd": str(self.workspace_dir), "roots": [str(self.workspace_dir)]}
        status, reply = self._http_json("POST", "/ask", user, payload, timeout=15.0)
        assert status in (200, 202), f"POST /ask 失败: status={status}, reply={reply}"
        request_id = str(reply.get("request_id") or "").strip()
        assert request_id, f"POST /ask 缺少 request_id: {reply}"
        rec = AcceptedRecord(user=user, request_id=request_id, goal=goal, token=token)
        self.accepted.append(rec)
        return rec

    def poll_result(self, user: G170User, request_id: str, *, timeout: float = 60.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        last_status = 0
        last_body: dict[str, Any] = {}
        while time.monotonic() < deadline:
            status, body = self._http_json("GET", f"/result/{request_id}", user, timeout=10.0)
            last_status, last_body = status, body
            if status == 200 and str(body.get("status") or "") in TERMINAL_STATUSES:
                return body
            time.sleep(0.1)
        raise AssertionError(
            f"request_id={request_id} ({user.name}) 在 {timeout}s 内未到达终态；"
            f"最后一次 HTTP {last_status}: {last_body}"
        )

    def ask_and_wait(self, user: G170User, goal: str, token: str, *, timeout: float = 30.0) -> AcceptedRecord:
        rec = self.ask(user, goal, token)
        res = self.poll_result(user, rec.request_id, timeout=timeout)
        assert res.get("ok") is True and res.get("status") == "done", f"期望答复成功，实际: {res}"
        rec.answered_before_kill = True
        rec.reply_text = str(res.get("response") or "")
        assert f"G170_REPLY[{token}]" in rec.reply_text, f"答复内容不匹配: {rec.reply_text!r}"
        return rec

    def list_sessions(self, user: G170User) -> list[dict[str, Any]]:
        status, body = self._http_json("POST", "/client/history", user, {"operation": "list", "limit": 50})
        assert status == 200 and body.get("ok") is True, f"list_sessions 失败 ({user.name}): {status} {body}"
        items = body.get("items")
        assert isinstance(items, list), body
        return items

    def get_history(self, user: G170User) -> list[dict[str, Any]]:
        status, body = self._http_json(
            "POST",
            "/client/history",
            user,
            {"conversation_id": user.conversation_id, "limit": 100},
        )
        assert status == 200 and body.get("ok") is True, f"get_history 失败 ({user.name}): {status} {body}"
        turns = body.get("turns")
        assert isinstance(turns, list), body
        return turns

    def seed_three_users_baseline(self) -> list[AcceptedRecord]:
        """让 3 个人轮流各说一句并正常答完，作为断电前共同基线。"""
        baseline: list[AcceptedRecord] = []
        for idx, user in enumerate(self.users, start=1):
            tok = f"TOK_{self.scenario}_BASE_{user.name.upper()}_{idx}"
            rec = self.ask_and_wait(user, f"基线问题 {idx} {tok}", tok)
            baseline.append(rec)
        return baseline

    def restart_and_verify_all(self, *, expect_post_restart_user: G170User | None = None) -> float:
        """重启同一个家目录的网关，并在 60 秒内核对全部 6 项硬指标。返回恢复耗时（秒）。"""
        restart_started = time.monotonic()
        self.start()

        # 1. 每条已受理消息在 60 秒内必须有答复或清楚的“被中断/失败”状态，不许停在处理中
        results_by_id: dict[str, dict[str, Any]] = {}
        for rec in self.accepted:
            remaining = max(1.0, 60.0 - (time.monotonic() - restart_started))
            res = self.poll_result(rec.user, rec.request_id, timeout=remaining)
            results_by_id[rec.request_id] = res
            status = str(res.get("status") or "")
            assert status in TERMINAL_STATUSES, f"未达终态: {rec.request_id} -> {res}"
            if rec.answered_before_kill:
                assert res.get("ok") is True and status == "done", (
                    f"杀前已答完的消息重启后状态异常: {rec.request_id} -> {res}"
                )
            else:
                if res.get("ok") is True:
                    assert status == "done" and f"G170_REPLY[{rec.token}]" in str(res.get("response") or ""), res
                else:
                    assert status in INTERRUPTED_OR_FAILED_STATUSES, res
                    assert res.get("error_code") or res.get("interruption_reason") or res.get("error"), (
                        f"中断消息缺少清楚的状态说明: {res}"
                    )

        recovery_seconds = round(time.monotonic() - restart_started, 2)
        self.recovery_seconds = recovery_seconds
        assert recovery_seconds <= 60.0, f"恢复超过 60 秒: {recovery_seconds}s"

        # 2 & 3. 不许答两遍/出现两次；三个人对话列表和各自历史都在且顺序对
        for user in self.users:
            sessions = self.list_sessions(user)
            conv_ids = [str(item.get("conversation_id") or "") for item in sessions]
            assert user.conversation_id in conv_ids, (
                f"用户 {user.name} 对话列表缺少 {user.conversation_id}: {conv_ids}"
            )
            turns = self.get_history(user)
            seen_req_ids: list[str] = []
            seen_user_tokens: list[str] = []
            for turn in turns:
                rid = str(turn.get("request_id") or "").strip()
                if rid:
                    assert rid not in seen_req_ids, f"用户 {user.name} 历史出现重复 request_id={rid}: {turns}"
                    seen_req_ids.append(rid)
                u_msg = str(turn.get("user_message") or "")
                a_msg = str(turn.get("assistant_message") or "")
                tok = _extract_token(u_msg)
                if tok:
                    assert tok not in seen_user_tokens, f"用户 {user.name} 历史出现重复消息 {tok}: {turns}"
                    seen_user_tokens.append(tok)
                    # 如果有答复，确认答复与该消息匹配且没有拼进两遍答复
                    if a_msg:
                        expected_reply = f"G170_REPLY[{tok}]"
                        assert a_msg.count(expected_reply) <= 1, (
                            f"用户 {user.name} 同一消息被答两遍: {a_msg!r}"
                        )

            expected_user_records = [r for r in self.accepted if r.user.name == user.name]
            expected_done_tokens = [
                r.token
                for r in expected_user_records
                if results_by_id[r.request_id].get("ok") is True
            ]
            observed_done_tokens = [t for t in seen_user_tokens if t in set(expected_done_tokens)]
            assert observed_done_tokens == expected_done_tokens, (
                f"用户 {user.name} 历史缺失或乱序: expected={expected_done_tokens}, observed={observed_done_tokens}, "
                f"all_turns={turns}"
            )

        # 5. 重启后立刻再问一句，能正常答
        followup_user = expect_post_restart_user or self.users[0]
        post_tok = f"TOK_{self.scenario}_POST_RESTART"
        post_rec = self.ask(followup_user, f"重启后立刻新问 {post_tok}", post_tok)
        post_res = self.poll_result(followup_user, post_rec.request_id, timeout=30.0)
        assert post_res.get("ok") is True and post_res.get("status") == "done", (
            f"重启后新问失败: {post_res}"
        )
        assert f"G170_REPLY[{post_tok}]" in str(post_res.get("response") or ""), post_res

        # 4. 杀之前答完的话，用搜索能搜到；管理员的网关历史里也有
        self._verify_search_and_admin_history()

        # 6. 数据库用 PRAGMA integrity_check 查是 ok
        self._verify_all_sqlite_integrity()

        return recovery_seconds

    def _verify_search_and_admin_history(self) -> None:
        kept_files.declare_writable_process()
        main_home = home_paths(self.agent_home)
        main_owner_home = resolve_owner_home(self.agent_home, OwnerIdentity.local_main())
        gw_root = runtime_paths_for_agent(None, main_owner_home.home_dir, main_home)["gateway_workspace"]
        gw_paths = gateway_paths_from_root(gw_root)
        history_index = GatewayHistoryIndex(gw_paths)

        pre_kill_done = [rec for rec in self.accepted if rec.answered_before_kill]
        assert pre_kill_done, "本场景至少应有杀前答完的消息可供检索和历史核对"

        # 4a. 每个用户各自会话检索能搜到杀前答完的话
        for user in self.users:
            user_done = [rec for rec in pre_kill_done if rec.user.name == user.name]
            if not user_done:
                continue
            owner_home = resolve_owner_home(self.agent_home, user.owner)
            scoped_home = home_paths_with_owner(main_home, owner_home)
            rpaths = runtime_paths_for_agent(None, owner_home.home_dir, scoped_home)
            store = LocalStore(rpaths["local_store_path"], _managed_owner_root=owner_home.home_dir)
            for rec in user_done:
                hits = store.search(rec.token, limit=10)
                assert hits, (
                    f"用户 {user.name} 杀前已答完消息搜不到: token={rec.token}, request_id={rec.request_id}"
                )

        # 4b. 管理员网关历史里也能查到每条杀前答完的消息
        for rec in pre_kill_done:
            indexed = history_index.get(rec.request_id)
            assert indexed is not None, f"GatewayHistoryIndex 缺少杀前已答完请求: {rec.request_id}"
            assert str(indexed.get("id") or indexed.get("request_id") or "") == rec.request_id, indexed
            audit = request_outcome_records(
                gw_paths,
                OutcomeQuery(
                    allowed_owners=None,
                    thread_owners={},
                    thread_id="",
                    since=0.0,
                    limit=10,
                    request_id=rec.request_id,
                ),
            )
            assert audit["entries"], f"管理员审计网关历史缺少请求: {rec.request_id} -> {audit}"
            assert audit["entries"][0]["request_id"] == rec.request_id, audit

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


def wait_for_hook_file(path: Path, *, timeout: float = 30.0) -> None:
    _wait_until(lambda: path.is_file() and path.stat().st_size > 0, timeout=timeout, interval=0.02, desc=str(path))
