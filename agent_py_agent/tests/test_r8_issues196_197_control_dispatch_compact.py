"""Regression tests for GitHub Issues #196 & #197.

Issue #197: `/space` and `/team` dispatch in `_dispatch_gateway_conversation_control`
(both idle and active turns via POST /control, never falling through to `/stop`
or `UNKNOWN_CONVERSATION_CONTROL`).

Issue #196: Manual `/compact` and `/plugins@<id>` exceeding `HTTP_REQUEST_DEADLINE_SECONDS`
complete post-action metadata/checkpoint/receipt commits with a bounded short window
instead of failing with `503 GATEWAY_LOCK_BUSY` / `terminal_unknown` while keeping
`compact_generation == 0`.
"""
from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager
from http.client import HTTPConnection

import pytest

from agent_py_agent.agent.auth.manager import AuthManager
from agent_py_agent.agent.auth.middleware import AuthMiddleware
from agent_py_agent.agent.backends import ModelResponse
from agent_py_agent.agent.conversation.compact import (
    ConversationCompactOptions,
    prepare_conversation_context,
)
from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import (
    http_handlers,
    http_lanes,
    http_service,
    plugin_command_service,
)
from agent_py_agent.agent.gateway_parts.bounded_http_server import GatewayBoundedHTTPServer
from agent_py_agent.agent.gateway_parts.io import (
    locked_file_transition,
    write_json_file_atomic,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.request_worker import ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.status_publication import GatewayStatusPublisher
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.tooling.runtime_contracts import ProviderToolCapability

IDLE_STOP_TEXT = "当前没有运行中的内容，无需停止。"


def _native_test_capability(provider: str, endpoint: str) -> ProviderToolCapability:
    return ProviderToolCapability(
        provider=provider,
        endpoint=endpoint,
        model="test-model",
        stream=False,
        native_supported=True,
        evidence="test_backend_declares_native_tools",
    )


@contextmanager
def _hold_lock(lock, *, max_hold_seconds: float = 4.0):
    ready, release = threading.Event(), threading.Event()

    def hold() -> None:
        with lock:
            ready.set()
            release.wait(max_hold_seconds)

    thread = threading.Thread(target=hold, daemon=True)
    thread.start()
    try:
        assert ready.wait(2.0)
        yield
    finally:
        release.set()
        thread.join(2.0)
        assert not thread.is_alive()


def _make_gateway_server(
    tmp_path,
    monkeypatch,
    *,
    business_spaces_enabled: bool = True,
    request_deadline_seconds: float = 10.0,
    model_context_window_tokens: int = 20_000,
    max_tokens: int = 4_096,
):
    monkeypatch.setattr(http_lanes, "HTTP_REQUEST_DEADLINE_SECONDS", request_deadline_seconds)
    monkeypatch.setattr(http_lanes, "HTTP_STATUS_LANE_DEADLINE_SECONDS", min(0.2, request_deadline_seconds))
    home_root = tmp_path / "home"
    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            model_context_window_tokens=model_context_window_tokens,
            max_tokens=max_tokens,
            gateway_per_user_owner_scoping=False,
            business_spaces_enabled=business_spaces_enabled,
            my_agent_home=str(home_root),
        ),
        tmp_path / "workspace",
    )
    paths = gateway_paths_from_root(home_root / "gateway")
    ensure_gateway_folders(paths)
    service = http_service.GatewayHTTPServer(0, paths)
    service.agent = agent
    service.auth_middleware = AuthMiddleware(
        AuthManager(admin_user_id="admin", auth_enabled=True),
        auth_token="r8-test-token",
    )
    service.status_publisher = GatewayStatusPublisher(
        lambda: http_handlers.collect_gateway_status(
            service, watch_counts=service.status_publisher.watch_refresh
        ),
        http_handlers._STATUS_COUNTS_REFRESH_SECONDS,
    )
    monkeypatch.setattr(http_service, "_server_instance", service)
    listener = GatewayBoundedHTTPServer(
        ("127.0.0.1", 0),
        http_service.GatewayHTTPHandler,
        control_lane_workers=2,
    )
    thread = threading.Thread(target=listener.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    return listener, service, agent, paths, thread


@contextmanager
def _running_gateway(
    tmp_path,
    monkeypatch,
    *,
    business_spaces_enabled: bool = True,
    request_deadline_seconds: float = 10.0,
):
    listener, service, agent, paths, thread = _make_gateway_server(
        tmp_path,
        monkeypatch,
        business_spaces_enabled=business_spaces_enabled,
        request_deadline_seconds=request_deadline_seconds,
    )
    try:
        status, _, _ = _http_json(listener.server_address, "GET", "/status")
        assert status == 200
        yield listener.server_address, agent, paths
    finally:
        listener.shutdown()
        listener.server_close()
        service.stop()
        thread.join(2.0)
        assert not thread.is_alive()


def _http_json(
    address: tuple[str, int],
    method: str,
    path: str,
    body: dict | None = None,
    *,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, dict, dict]:
    headers = {
        "X-Gateway-Token": "r8-test-token",
        "X-Channel": "chat",
        "X-User-Id": "admin",
        "Content-Type": "application/json",
    }
    if extra_headers:
        headers.update(extra_headers)
    client = HTTPConnection(*address, timeout=10.0)
    try:
        client.request(method, path, body=None if body is None else json.dumps(body), headers=headers)
        resp = client.getresponse()
        raw = resp.read()
        return resp.status, dict(resp.getheaders()), json.loads(raw.decode("utf-8"))
    finally:
        client.close()


def _post_control(
    address: tuple[str, int],
    command: str,
    *,
    message_id: str,
    conversation_id: str = "conv-r8",
) -> tuple[int, dict, dict]:
    return _http_json(
        address,
        "POST",
        "/control",
        {
            "command": command,
            "conversation_id": conversation_id,
            "metadata": {"message_id": message_id},
        },
    )


def _bind_thread_and_messages(agent: SimpleAgent, *, conversation_id: str = "conv-r8") -> str:
    thread = agent.conversation_store.threads.get_or_create(
        {
            "canonical_user_id": "admin",
            "channel": "chat",
            "channel_conversation_id": conversation_id,
            "channel_user_id": "admin",
            "owner_id": agent.home_paths.owner_id,
            "owner_home": str(agent.home_paths.owner_home_dir),
        }
    )
    for role in ("user", "assistant"):
        agent.conversation_store.messages.append(
            {
                "thread_id": thread.thread_id,
                "role": role,
                "content": f"需要压缩的 {role} 消息 " + "详细对话历史。" * 2_500,
                "channel": "chat",
            }
        )
    return thread.thread_id


# ---------------------------------------------------------------------------
# Issue #197: /space & /team dispatch in _dispatch_gateway_conversation_control
# ---------------------------------------------------------------------------


def test_issue197_space_and_team_idle_and_active_post_control(tmp_path, monkeypatch) -> None:
    with _running_gateway(tmp_path, monkeypatch, business_spaces_enabled=True) as (addr, agent, paths):
        # 1. Idle /space list & bare /space via POST /control
        status, _, body = _post_control(addr, "/space list", message_id="msg-space-list-1")
        assert status == 200, body
        assert body["ok"] is True
        assert body["control_state"] == "completed"
        assert IDLE_STOP_TEXT not in body["message"]

        status, _, body = _post_control(addr, "/space", message_id="msg-space-bare-1")
        assert status == 200, body
        assert body["ok"] is True
        assert IDLE_STOP_TEXT not in body["message"]

        # 2. Create, get, use, and clear space via POST /control
        status, _, created = _post_control(addr, "/space create 测试空间", message_id="msg-space-create-1")
        assert status == 200 and created["ok"] is True, created
        space_id = created["details"]["business"]["data"]["space_id"]
        assert "测试空间" in created["message"]

        status, _, fetched = _post_control(addr, f"/space get {space_id}", message_id="msg-space-get-1")
        assert status == 200 and fetched["ok"] is True, fetched
        assert space_id in fetched["message"]

        status, _, used = _post_control(addr, f"/space use {space_id}", message_id="msg-space-use-1")
        assert status == 200 and used["ok"] is True, used
        assert space_id in used["message"]

        status, _, cleared = _post_control(addr, "/space clear", message_id="msg-space-clear-1")
        assert status == 200 and cleared["ok"] is True, cleared
        assert "默认" in cleared["message"]

        # 3. /team list on a bound conversation thread (with a real background agent)
        bg_status, _, bg_created = _http_json(
            addr,
            "POST",
            "/client/business",
            {
                "action": "background_agents.create",
                "params": {"space_id": space_id, "name": "后台巡检员"},
                "request_id": "req-bg-create-1-r8",
                "idempotency_key": "idem-bg-create-1-r8",
            },
            extra_headers={"X-Conversation-Id": "conv-r8"},
        )
        assert bg_status == 200 and bg_created.get("error") is None, bg_created
        bg_id = bg_created["data"]["agent"]["agent_id"]

        status, _, team_list = _post_control(addr, "/team list", message_id="msg-team-list-1")
        assert status == 200 and team_list["ok"] is True, team_list
        assert "后台巡检员" in team_list["message"]
        assert IDLE_STOP_TEXT not in team_list["message"]

        status, _, team_get = _post_control(addr, f"/team get {bg_id}", message_id="msg-team-get-1")
        assert status == 200 and team_get["ok"] is True, team_get
        assert bg_id in team_get["message"]

        # 4. /team list on an unbound conversation never falls through to /stop
        status, _, unbound_team = _post_control(
            addr,
            "/team list",
            message_id="msg-team-unbound-1",
            conversation_id="conv-unbound",
        )
        assert status == 200
        assert unbound_team["ok"] is False
        assert unbound_team["error_code"] == "ACTOR_REQUIRED"
        assert IDLE_STOP_TEXT not in unbound_team["message"]

        # 5. Active turn: /space list & /team list must NOT fall through to UNKNOWN_CONVERSATION_CONTROL
        write_json_file_atomic(
            paths.processing / "req-active-r8.json",
            {
                "id": "req-active-r8",
                "request_id": "req-active-r8",
                "kind": "ask",
                "goal": "active task",
                "status": "processing",
                "user_id": "admin",
                "metadata": {"user_id": "admin", "channel": "chat"},
                "conversation": {
                    "channel": "chat",
                    "channel_conversation_id": "conv-r8",
                    "channel_user_id": "admin",
                    "canonical_user_id": "admin",
                },
            },
        )
        status, _, active_space = _post_control(addr, "/space list", message_id="msg-space-active-1")
        assert status == 200 and active_space["ok"] is True, active_space
        assert active_space.get("error_code", "") != "UNKNOWN_CONVERSATION_CONTROL"

        status, _, active_team = _post_control(addr, "/team list", message_id="msg-team-active-1")
        assert status == 200 and active_team["ok"] is True, active_team
        assert active_team.get("error_code", "") != "UNKNOWN_CONVERSATION_CONTROL"

        # 6. Unsupported subcommands return structured UNSUPPORTED_BUSINESS_COMMAND, never /stop
        status, _, bad_space = _post_control(addr, "/space unsupported-op", message_id="msg-space-bad-1")
        assert status == 200 and bad_space["ok"] is False
        assert bad_space["error_code"] == "UNSUPPORTED_BUSINESS_COMMAND"
        assert IDLE_STOP_TEXT not in bad_space["message"]


def test_issue197_space_when_disabled_returns_host_not_ready_not_stop(tmp_path, monkeypatch) -> None:
    with _running_gateway(tmp_path, monkeypatch, business_spaces_enabled=False) as (addr, _agent, _paths):
        status, _, body = _post_control(addr, "/space list", message_id="msg-space-disabled-1")
        assert status == 200
        assert body["ok"] is False
        assert body["error_code"] == "HOST_NOT_READY"
        assert IDLE_STOP_TEXT not in body["message"]


# ---------------------------------------------------------------------------
# Issue #196: Manual /compact & /plugins@<id> > HTTP_REQUEST_DEADLINE_SECONDS
# ---------------------------------------------------------------------------


def test_issue196_manual_compact_exceeding_http_deadline_commits_cleanly(tmp_path, monkeypatch) -> None:
    class SlowSummaryBackend:
        name = "slow-summary-test"

        def probe_tool_capability(self):
            return _native_test_capability(self.name, "local://slow-summary-test")

        def generate(self, prompt: str, **_kwargs) -> ModelResponse:
            del prompt
            # Exceed HTTP_REQUEST_DEADLINE_SECONDS (0.25s) cleanly
            time.sleep(0.6)
            return ModelResponse(text="超过HTTP初始期限后仍正常提交的摘要", backend=self.name)

    with _running_gateway(tmp_path, monkeypatch, request_deadline_seconds=0.25) as (addr, agent, _paths):
        agent.backend = SlowSummaryBackend()
        thread_id = _bind_thread_and_messages(agent)

        status, _, body = _post_control(addr, "/compact 保留关键事实", message_id="msg-compact-slow-1")
        assert status == 200, body
        assert body["ok"] is True, body
        assert body["control_state"] == "completed", body
        assert body.get("error_code", "") != "GATEWAY_LOCK_BUSY"
        assert "Context compacted · generation 1" in body["message"]

        thread = agent.conversation_store.threads.load(thread_id)
        assert thread is not None
        assert thread.compact_generation == 1
        assert thread.compact_checkpoint_id

        # Status reconciliation also sees completed, not terminal_unknown
        op_id = body["operation_id"]
        st_status, _, st_body = _http_json(addr, "GET", f"/control-status/{op_id}")
        assert st_status == 200
        assert st_body["control_state"] == "completed"


def test_issue196_contended_post_llm_commit_lock_still_bounds_with_lock_busy(tmp_path, monkeypatch) -> None:
    """If a post-LLM metadata commit lock is genuinely deadlocked beyond the bounded commit
    window, it must fail closed with GatewayLockDeadlineExpired (503 / unknown), not hang forever.
    """
    post_llm_started: list[float] = []

    class SlowSummaryBackend:
        name = "contended-summary-test"

        def probe_tool_capability(self):
            return _native_test_capability(self.name, "local://contended-summary-test")

        def generate(self, prompt: str, **_kwargs) -> ModelResponse:
            del prompt
            time.sleep(0.35)
            post_llm_started.append(time.monotonic())
            return ModelResponse(text="摘要正文", backend=self.name)

    with _running_gateway(tmp_path, monkeypatch, request_deadline_seconds=0.25) as (addr, agent, _paths):
        agent.config.gateway_http_queue_timeout_seconds = 0.2
        agent.backend = SlowSummaryBackend()
        thread_id = _bind_thread_and_messages(agent)
        thread_path = agent.conversation_store.storage.thread_path(thread_id)

        with _hold_lock(locked_file_transition(thread_path), max_hold_seconds=10.0):
            status, headers, body = _post_control(addr, "/compact", message_id="msg-compact-contended-1")
            post_llm_elapsed = time.monotonic() - post_llm_started[0]

        assert post_llm_elapsed < 5.0, f"contended post-LLM commit hung too long: {post_llm_elapsed:.2f}s"
        assert status == 503, body
        assert body["error_code"] == "GATEWAY_LOCK_BUSY"
        assert body["effect_outcome"] == "unknown"
        assert "Retry-After" not in headers
        assert body["status_path"].startswith("/control-status/")


def test_issue196_expired_prestart_deadline_still_rejected_before_commit_scope(tmp_path, monkeypatch) -> None:
    with _running_gateway(tmp_path, monkeypatch, request_deadline_seconds=0.2) as (addr, agent, _paths):
        _bind_thread_and_messages(agent)
        # Hold the control operation lock path before entering _execute_compact_control
        cmd = parse_conversation_control("/compact")
        assert cmd is not None
        from agent_py_agent.agent.gateway_parts.control_operation_service import (
            gateway_control_operation_identity,
            gateway_control_operation_transition,
        )
        from agent_py_agent.agent.gateway_parts.control_service import GatewayControlScope

        scope = GatewayControlScope(
            "admin",
            "chat",
            "conv-r8",
            metadata={"message_id": "msg-prestart-expired"},
        )
        op_id, _ = gateway_control_operation_identity(scope, "/compact")
        with _hold_lock(gateway_control_operation_transition(agent.home_paths.root and gateway_paths_from_root(agent.home_paths.root / "gateway"), op_id)):
            status, headers, body = _post_control(addr, "/compact", message_id="msg-prestart-expired")
        assert status == 503
        assert body["error_code"] == "GATEWAY_LOCK_BUSY"
        assert body["effect_outcome"] == "not_started"
        assert headers.get("Retry-After") == "1"


def test_issue196_plugins_slow_io_via_control_and_client_plugins(tmp_path, monkeypatch) -> None:
    with _running_gateway(tmp_path, monkeypatch, request_deadline_seconds=0.25) as (addr, _agent, paths):
        post_action_path = paths.root / "plugin-post-action.json"

        class SlowPluginManager:
            def catalog(self):
                return type("Cat", (), {"revision": "rev-1"})()

            def command(self, text: str, *, revision: str = "", request_id: str = "", **_kwargs):
                del revision
                time.sleep(0.55)  # > 0.25s HTTP_REQUEST_DEADLINE_SECONDS
                write_json_file_atomic(post_action_path, {"command": text, "request_id": request_id})
                return {
                    "ok": True,
                    "message": f"插件执行完成：{text}",
                    "request_id": request_id,
                    "error_code": "",
                }

        monkeypatch.setattr(plugin_command_service, "_scope_management", lambda *_a, **_k: SlowPluginManager())
        monkeypatch.setattr(plugin_command_service, "_management", lambda *_a, **_k: SlowPluginManager())

        # 1. Via POST /control (/plugins@demo run)
        status, _, body = _post_control(addr, "/plugins@demo run", message_id="msg-plugin-slow-1")
        assert status == 200, body
        assert body["ok"] is True
        assert body["control_state"] == "completed"
        assert "插件执行完成" in body["message"]
        assert json.loads(post_action_path.read_text(encoding="utf-8"))["command"] == "/plugins@demo run"

        # 2. Via POST /client/plugins (plugin_http_response)
        p_status, _, p_body = _http_json(
            addr,
            "POST",
            "/client/plugins",
            {
                "operation": "command",
                "command": "/plugins@demo run",
                "conversation_id": "conv-r8",
                "plugin_request_id": "plugreq-slow-1",
            },
        )
        assert p_status == 200, p_body
        assert p_body["ok"] is True
        assert p_body["request_id"] == "plugreq-slow-1"


def test_issue196_auto_compact_outside_http_unchanged(tmp_path) -> None:
    class AutoBackend:
        name = "auto-compact-test"

        def probe_tool_capability(self):
            return _native_test_capability(self.name, "local://auto-compact-test")

        def generate(self, prompt: str, **_kwargs) -> ModelResponse:
            del prompt
            return ModelResponse(text="自动压缩摘要", backend=self.name)

    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            model_context_window_tokens=20_000,
            max_tokens=4_096,
            gateway_per_user_owner_scoping=False,
        ),
        tmp_path,
    )
    agent.backend = AutoBackend()
    thread_id = _bind_thread_and_messages(agent)
    thread = agent.conversation_store.threads.require(thread_id)
    result = prepare_conversation_context(
        agent,
        agent.conversation_store,
        thread,
        options=ConversationCompactOptions(force=True),
    )
    assert result.compacted is True
    assert result.thread.compact_generation == 1


def test_issue196_post_action_commit_scope_counts_down_and_aborts_contended_run_index_lock(tmp_path) -> None:
    """`gateway_post_action_commit_scope(2.0)` must expose strictly decreasing remaining time
    to `0.0` via `gateway_request_remaining_seconds()` / `retry_remaining_seconds()`, aborting a
    3.3s contended `SubagentRunIndex` write lock in ~2.0s with `BlockingIOError`.
    """
    from agent_py_agent.agent.concurrency.retry import retry_remaining_seconds
    from agent_py_agent.agent.gateway_parts.io import (
        gateway_post_action_commit_scope,
        gateway_request_deadline_scope,
        gateway_request_remaining_seconds,
    )
    from agent_py_agent.agent.subagents.services.persistence.run_index import SubagentRunIndex

    # 1. Verify default budget comes from AgentConfig.gateway_http_queue_timeout_seconds and counts down
    with gateway_request_deadline_scope(10.0, http=True):
        with gateway_post_action_commit_scope():
            first = gateway_request_remaining_seconds()
            first_retry = retry_remaining_seconds()
            assert first is not None and first_retry is not None
            expected_default = AgentConfig().gateway_http_queue_timeout_seconds
            assert 0.0 < first <= expected_default
            time.sleep(0.08)
            second = gateway_request_remaining_seconds()
            second_retry = retry_remaining_seconds()
            assert second is not None and second_retry is not None
            assert second < first - 0.03
            assert second_retry < first_retry - 0.03

    # 2. Verify a 3.3s contended run_index write lock aborts in ~2.0s with BlockingIOError
    from agent_py_agent.agent.io.sqlite_pool import nonblocking_sqlite_checkout

    workspace = tmp_path / "run-index-ws"
    workspace.mkdir(parents=True, exist_ok=True)
    index = SubagentRunIndex(workspace)

    held, release = threading.Event(), threading.Event()

    def hold_writer() -> None:
        with index.connect(write=True):
            held.set()
            release.wait(3.3)

    holder = threading.Thread(target=hold_writer, daemon=True)
    holder.start()
    try:
        assert held.wait(2.0)
        started = time.monotonic()
        with gateway_request_deadline_scope(10.0, http=True):
            with gateway_post_action_commit_scope(2.0):
                with pytest.raises(BlockingIOError):
                    while True:
                        remaining = retry_remaining_seconds()
                        if remaining is not None and remaining <= 0.0:
                            raise BlockingIOError("post-action commit retry budget expired")
                        try:
                            with nonblocking_sqlite_checkout(), index.connect(write=True):
                                pass
                            break
                        except Exception as exc:  # sqlite3.OperationalError / BlockingIOError when busy
                            if "locked" not in str(exc).lower() and not isinstance(exc, BlockingIOError):
                                raise
                            time.sleep(min(0.05, max(0.0, remaining if remaining is not None else 0.05)))
        elapsed = time.monotonic() - started
        assert 1.7 <= elapsed < 2.8, f"expected ~2.0s abort on 3.3s lock, got {elapsed:.2f}s"
    finally:
        release.set()
        holder.join(5.0)
        assert not holder.is_alive()
