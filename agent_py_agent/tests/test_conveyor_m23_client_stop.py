from __future__ import annotations

import threading
from io import BytesIO
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from agent_py_agent.agent.concurrency.interrupt import register_interruptible, wait_interruptibly
from agent_py_agent.agent.conversation.control_commands import (
    ConversationControlCommand,
    ConversationTaskStatus,
    parse_conversation_control,
    render_conversation_task_status,
    session_task_interrupt_name,
)
from agent_py_agent.agent.gateway_parts.io import read_json_file
from agent_py_agent.agent.gateway_parts.queue_service import claim_request
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.cli.chat_client_context import GatewayChatClientAgent, _http_error_json
from agent_py_agent.cli.chat_parts import (
    control_runtime,
    gateway_client,
    tui_actions,
    tui_threading,
)
from agent_py_agent.tests.support.slice_clock import slice_clock
from agent_py_agent.tests.test_conveyor_m21_turn_stop import _dispatch, _queued, _thread
from agent_py_agent.tests.test_conveyor_m21_turn_stop import gateway as gateway


def _execution(post):
    agent = SimpleNamespace(config=SimpleNamespace(gateway_port=18123), post_gateway_json=post)
    return control_runtime.ChatControlExecution(
        agent, True, control_runtime.ChatControlState(False, 0, "", 0.0, "m23-session")
    )


@pytest.mark.parametrize(("operation", "target", "scope"), [
    ("", "", "thread"), ("session", "", "session"), ("thread", "thread-old", "thread"),
])
def test_stop_retries_busy_response_with_same_identity(monkeypatch, operation, target, scope):
    calls = []
    sleeps = []
    monkeypatch.setattr(gateway_client.time, "sleep", sleeps.append)

    def post(path, body, *, timeout):
        calls.append((path, dict(body)))
        if len(calls) == 1:
            return 503, {"error": "busy"}
        return 200, {"ok": True, "kind": "stop", "control_state": "completed"}

    command = ConversationControlCommand("stop", operation=operation, target_id=target)
    result = control_runtime.execute_chat_control(_execution(post), command, message_id="m23-retry")
    assert calls[0][0] == "/client/turn-stop"
    assert len(calls) == 2 and calls[0] == calls[1]
    assert calls[0][1]["message_id"] == "m23-retry"
    assert calls[0][1]["scope"] == scope
    assert calls[0][1].get("thread_id", "") == target
    assert sleeps == [0.2] and result.ok


def test_status_503_is_silent_if_the_next_response_succeeds(monkeypatch):
    calls = []
    monkeypatch.setattr(gateway_client.time, "sleep", lambda _: None)

    def post(path, body, *, timeout):
        calls.append(path)
        if len(calls) == 1:
            return 503, {}
        return 200, {"ok": True, "message": "status loaded"}

    result = control_runtime.execute_chat_control(_execution(post), parse_conversation_control("/status"))
    assert len(calls) == 2 and result.ok
    assert result.message == "status loaded"


def test_status_warns_after_third_busy_response_and_clears_on_recovery(monkeypatch):
    calls, waits, notices = [], [], []
    monkeypatch.setattr(gateway_client.time, "sleep", waits.append)

    def post(path, body, *, timeout):
        calls.append(path)
        if len(calls) <= 3:
            return 503, {}
        return 200, {"ok": True, "message": "status loaded"}

    base = _execution(post)
    execution = control_runtime.ChatControlExecution(
        base.agent, True, base.state, on_status_sync=lambda ok: notices.append((len(calls), ok)),
    )
    result = control_runtime.execute_chat_control(execution, parse_conversation_control("/status"))
    assert result.ok and notices == [(3, False), (4, True)]
    assert waits == [0.2, 0.4, 0.8]


def test_notice_banner_waits_for_three_busy_responses():
    debounce = tui_threading._NoticeWarnDebounce()
    failures = [debounce.should_publish(False, debounce.last_success_at + 10, http_status=503) for _ in range(3)]
    assert failures == [False, False, True]
    assert debounce.should_publish(True, debounce.last_success_at + 10)


def test_status_text_renders_background_root_and_stop_hint():
    status = ConversationTaskStatus(background_roots=[{
        "thread_id": "thread-earlier", "title": "Earlier task", "kind": "dispatch", "started_at": 1764000000.0,
    }])
    text = render_conversation_task_status(status)
    assert all(value in text for value in ("thread-earlier", "Earlier task", "dispatch", "2025", "/stop all", "/stop thread"))


def _real_client(gateway):
    agent, _, server = gateway
    return GatewayChatClientAgent(
        None, SimpleNamespace(gateway_port=server.server.server_address[1]),
        agent.root, [agent.root], agent.home_paths, owner_identity=OwnerIdentity.provider_user("feishu", "u-1"),
    )


def _control(client, raw, message_id=""):
    command = parse_conversation_control(raw, allow_scoped_stop=True)
    assert command is not None and command.valid
    state = control_runtime.ChatControlState(False, 0, "", 0.0, "c-1")
    return control_runtime.execute_chat_control(control_runtime.ChatControlExecution(client, True, state),
                                                command, message_id=message_id)


# 函数用途: 首份会话状态还在生成时服务端让客户端稍后再查，照做到状态发布为止。
def _published_status(client):
    while True:
        status = _control(client, "/status")
        if status.error_code != "CONVERSATION_STATUS_SNAPSHOT_PENDING":
            return status


@pytest.mark.parametrize("reported_status", [0, 503])
def test_real_lost_stop_response_replays_receipt_after_new_and_rejects_changed_target(gateway, monkeypatch, reported_status):
    slice_clock(monkeypatch, control_runtime, gateway_client)  # 客户端的十秒预算不由机器快慢用掉
    client = _real_client(gateway)
    earlier = _thread(gateway)
    queued = _queued(gateway, earlier, "m23-queued-before-new")
    post = client.post_gateway_json
    attempts = []

    def lose_response(path, payload, *, timeout):
        status, result = post(path, payload, timeout=timeout)
        if path == "/client/turn-stop":
            attempts.append((dict(payload), status, result))
            if len(attempts) == 1:
                return reported_status, {}
        return status, result

    monkeypatch.setattr(client, "post_gateway_json", lose_response)
    first = _control(client, "/stop", "m23-same-target")
    assert first.ok and first.details["queued_cancelled"] == 1
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert attempts[0][0]["message_id"] == "m23-same-target"
    paths = gateway[1]
    assert claim_request(paths, queued) is None
    assert read_json_file(paths.terminal / queued.name)["terminal_response"]["status"] == "cancelled"
    assert not (paths.processing / queued.name).exists()

    reset = _control(client, "/new", "m23-new")
    assert reset.ok and reset.details["view_reset"]
    current = _thread(gateway)
    assert current.thread_id != earlier.thread_id
    later = _queued(gateway, current, "m23-queued-after-new")
    replay = _control(client, "/stop", "m23-same-target")
    assert replay.operation_id == first.operation_id and replay.details == first.details
    conflict = _control(client, f"/stop thread {current.thread_id}", "m23-same-target")
    assert attempts[-1][1] == 409
    assert conflict.control_state == "conflict" and conflict.error_code == "IDEMPOTENCY_CONFLICT"
    assert conflict.message and not read_json_file(later).get("cancel_requested")
    previous_queued = _queued(gateway, earlier, "m23-new-work-on-previous-thread")
    targeted = _control(client, f"/stop thread {earlier.thread_id}")
    assert targeted.ok and targeted.details["target_thread_ids"] == [earlier.thread_id]
    assert claim_request(paths, previous_queued) is None
    assert not read_json_file(later).get("cancel_requested")


def test_real_background_thread_survives_plain_stop_and_stops_with_session_scope(gateway):
    client = _real_client(gateway)
    earlier = _thread(gateway)
    turn = _dispatch(gateway, earlier)
    ready, stopped, release = threading.Event(), threading.Event(), threading.Event()

    def run():
        with register_interruptible(session_task_interrupt_name(turn)):
            ready.set()
            try:
                while not release.is_set():
                    wait_interruptibly(0.02)
            except InterruptedError:
                stopped.set()

    thread = threading.Thread(target=run)
    thread.start()
    try:
        ready.wait()
        reset = _control(client, "/new")
        assert reset.ok and reset.details["binding_confirmed"]
        assert reset.details["predecessor_thread_id"] == earlier.thread_id
        assert sum("旧会话仍有 1 个后台根" in line for line in reset.message.splitlines()) == 1
        store = gateway[0].conversation_store
        current = store.threads.require(reset.details["thread_id"])
        notices = [row for row in current.pending_host_notices if row["code"] == "BACKGROUND_ROOTS_CONTINUE"]
        assert len(notices) == 1 and notices[0]["details"]["count"] == "1"
        assert _control(client, "/stop").details["target_thread_ids"] == [current.thread_id]
        assert thread.is_alive() and not stopped.is_set()

        status = _published_status(client)
        assert status.ok and status.status is not None
        if status.status.background_roots:
            assert [row["thread_id"] for row in status.status.background_roots] == [earlier.thread_id]
            assert earlier.thread_id in status.message and "/stop all" in status.message
        else:
            assert status.delivery_status == "accepted" and status.status.state == "idle"
            assert status.status.subagent_total == 0
            assert "部分详情尚未核验。" not in status.message
            claim, error = store.claims.load_report(earlier.thread_id)
            assert error is None
            authority = claim["runtime_authority"]
            assert authority["claim_id"] == claim["claim_id"]
            assert authority["invocation_run_id"] == turn
            task = store.session_tasks.load(authority["task_id"])
            assert task is not None and task.status == "accepted"
            assert task.target_thread_id == earlier.thread_id and task.conversation_request_id == turn

        stop = _control(client, "/stop all")
        assert stop.ok and stop.details["stop_scope"] == "session"
        assert stop.details["target_thread_ids"] == sorted((current.thread_id, earlier.thread_id))
        assert stop.details["roots_stopped"] == 1
        thread.join()
        assert stopped.is_set() and not gateway[1].stop_request.exists()
        assert _published_status(client).ok
    finally:
        release.set()
        thread.join()


@pytest.mark.parametrize(("raw", "routes"), [
    ("/stop", ["/client/turn-stop", "/control"]),
    ("/stop all", ["/client/turn-stop"]),
    ("/stop thread thread-previous", ["/client/turn-stop"]),
])
def test_old_gateway_reports_supported_scope_without_retargeting(raw, routes):
    calls = []

    def post(path, body, *, timeout):
        calls.append(path)
        if path == "/client/turn-stop":
            return 404, {"error": "not found"}
        return 200, {"ok": True, "message": "stopped"}

    result = _control(_execution(post).agent, raw)
    assert calls == routes and "当前线程" in result.message
    assert result.ok == (raw == "/stop")


def test_stop_transport_budget_is_bounded_but_does_not_claim_a_server_terminal(monkeypatch):
    clock = [0.0]
    waits = []
    attempts = []

    def sleep(seconds):
        waits.append(seconds)
        clock[0] += seconds

    time = SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep)
    monkeypatch.setattr(gateway_client, "time", time)
    monkeypatch.setattr(control_runtime, "time", time)

    def post(path, payload, *, timeout):
        attempts.append((path, payload, timeout))
        clock[0] += min(3.0, timeout)
        return 503, {"error": "busy"}

    result = _control(_execution(post).agent, "/stop")
    assert result.control_state == "transport_unknown" and result.delivery_status == "unknown"
    assert clock[0] <= 10 and [p for p, _, _ in attempts] == ["/client/turn-stop"] * 3
    assert waits == [0.2, 0.4]
    assert all(row[1] == attempts[0][1] for row in attempts)


def test_scoped_stops_are_only_parsed_as_explicit_opt_in_commands():
    assert parse_conversation_control("请解释 /stop all", allow_scoped_stop=True) is None
    assert not parse_conversation_control("/stop all").valid
    assert not parse_conversation_control("/stop thread", allow_scoped_stop=True).valid
    assert parse_conversation_control("/stop thread thread-old", allow_scoped_stop=True).target_id == "thread-old"


def test_stop_retries_missing_status_with_frozen_execution_snapshot(monkeypatch):
    from copy import deepcopy

    expected = {"thread_id": "thread-current", "turn_id": "turn-current", "runtime_authority": {"run_id": "run-original"}}
    sent = []
    monkeypatch.setattr(gateway_client.time, "sleep", lambda _: None)

    def post(path, payload, *, timeout):
        sent.append((path, deepcopy(payload)))
        if len(sent) == 1:
            expected["runtime_authority"]["run_id"] = "run-later"
            return 0, {}
        return 200, {"ok": True, "kind": "stop", "control_state": "completed"}

    execution = control_runtime.ChatControlExecution(
        _execution(post).agent, True,
        control_runtime.ChatControlState(True, 0, "", 0.0, "session", "turn-current", expected_execution=expected),
    )
    result = control_runtime.execute_chat_control(execution, parse_conversation_control("/stop"))
    assert result.ok and len(sent) == 2 and sent[0] == sent[1]
    assert sent[0][1]["expected_execution"]["runtime_authority"] == {"run_id": "run-original"}


def test_credential_denial_404_preserves_reason_and_does_not_use_legacy_stop():
    calls = []

    def post(path, payload, *, timeout):
        calls.append(path)
        return 404, {"error_code": "LOCAL_CREDENTIAL_REQUIRED", "error": "credentials required"}

    result = _control(_execution(post).agent, "/stop")
    assert calls == ["/client/turn-stop"]
    assert result.error_code == "LOCAL_CREDENTIAL_REQUIRED" and result.control_state == "rejected"


def test_gateway_stop_key_uses_same_slash_dispatcher(monkeypatch):
    from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime

    commands = []
    monkeypatch.setattr(tui_actions, "_tui_submit_control_operation", lambda _, text: commands.append(text))
    params = SimpleNamespace(use_gateway=True, tui_runtime=TuiRuntime("m23-stop-key"))
    event = SimpleNamespace(app=SimpleNamespace(invalidate=lambda: None))
    tui_actions._dispatch_active_interrupt(event, params)
    assert commands == ["/stop"]


@pytest.mark.parametrize("decode", [control_runtime._http_error_body, _http_error_json])
def test_busy_http_error_response_is_closed(decode):
    response = BytesIO(b'{"error": "busy"}')
    decode(HTTPError("http://127.0.0.1:18123", 503, "busy", None, response))
    assert response.closed


def test_notices_poll_retries_busy_responses_before_showing_one_banner(monkeypatch):
    from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime

    client = GatewayChatClientAgent(None, SimpleNamespace(gateway_port=18123), None, [], None)
    codes = iter((503, 200, 503, 503, 503, 503))
    calls, waits, published = [], [], []

    def post(path, body, *, timeout):
        calls.append((path, body))
        code = next(codes)
        valid = {
            "ok": True, "binding_state": "empty", "thread_id": "", "conversation_id": "notice-session",
            "notices": [], "cursor": 0, "transcript_events": [], "event_cursor": 0, "event_stream_id": "",
        }
        return code, valid if code == 200 else {}

    monkeypatch.setattr(client, "post_gateway_json", post)
    runtime = TuiRuntime("notice-session")
    monkeypatch.setattr(runtime, "publish_background_sync_status", lambda *, ok: published.append(ok))
    monkeypatch.setattr(tui_threading, "_apply_gateway_background_snapshot", lambda *args: args[-2].get("ok") is True)

    def wait(seconds):
        waits.append(seconds)
        return len(waits) == 6

    stop = SimpleNamespace(is_set=lambda: False, wait=wait)
    tui_threading._run_background_notice_loop(stop, client, "notice-session", runtime, [None])
    assert published == [True, False]
    assert waits[0] == 0.2 and waits[2:] == [0.2, 0.4, 0.8, 1.6]
    assert len(calls) == 6 and all(call == calls[0] for call in calls)


def test_gateway_readiness_does_not_publish_transient_503(monkeypatch):
    from agent_py_agent.cli.chat_parts.gateway_client import NetworkGatewayObserver

    observer = NetworkGatewayObserver(SimpleNamespace(), "http://127.0.0.1:18123")
    results = iter(((503, {}), (200, {"status": "running", "pid": 42})))
    waits, states = [], []
    monkeypatch.setattr(observer, "request_json", lambda *a, **k: next(results))
    monkeypatch.setattr(gateway_client.time, "sleep", waits.append)
    result = observer.wait_for_readiness(None, timeout=2.0, on_observation=lambda state: states.append(state.state))
    assert result.ready and waits == [0.2] and states == ["ready"]


@pytest.mark.parametrize("transport", [0, 503])
def test_stop_outbox_survives_saturation_and_lost_transport_with_one_reply(tmp_path, monkeypatch, transport):
    from agent_py_agent.agent.conversation.control_commands import ConversationControlResult
    from agent_py_agent.cli.chat_parts.tui_control_delivery import TuiControlOperationEntry
    from agent_py_agent.tests.test_stop_convergence_state_machine import _reconciler

    seen, events, polls = [], [], []
    monkeypatch.setattr(gateway_client.time, "sleep", lambda _: None)

    def post(path, payload, *, timeout):
        seen.append((path, dict(payload)))
        if len(seen) <= 5:
            return transport, {"error_code": "GATEWAY_HTTP_BUSY", "effect_outcome": "not_started"} if transport else {}
        return 202, {"operation_id": "stable-op", "control_state": "stop_convergence_pending", "ok": True,
                     "delivery_status": "accepted"}

    def submit(entry):
        execution = control_runtime.ChatControlExecution(
            _execution(post).agent, True, control_runtime.ChatControlState(
                True, 0, "", 0.0, "session", entry.expected_turn_id))
        return control_runtime.execute_chat_control(execution, parse_conversation_control("/stop"),
                                                     message_id=entry.message_id)

    def status(operation_id):
        polls.append(operation_id)
        return ConversationControlResult("stop", True, "原回合已停止。", operation_id=operation_id,
                                         control_state="completed", delivery_status="accepted")

    entry = TuiControlOperationEntry("stable-stop", "/stop", "stop", expected_turn_id="original")
    worker = _reconciler(tmp_path, submit=submit, status=status, events=events)
    worker.enqueue(entry)
    worker._reconcile_one(entry)
    assert list(worker._read_entries()) == [entry.message_id]
    # 运输退避只更新临时提示，不消耗最终答复。
    assert events == [("error", "RuntimeError")]
    events.clear()
    restored = _reconciler(tmp_path, submit=submit, status=status, events=events)
    restored._reconcile_one(restored._read_entries()[entry.message_id])
    pending = restored._read_entries()[entry.message_id]
    assert pending.operation_id == "stable-op" and len(seen) == 6
    assert all(item == seen[0] for item in seen)
    assert seen[0][1]["expected_turn_id"] == "original" and seen[0][1]["message_id"] == "stable-stop"
    restored._reconcile_one(pending)
    assert polls == ["stable-op"] and not restored._read_entries()
    assert events == [("restore", "stable-stop"), ("complete", "stable-stop", "completed")]


@pytest.mark.parametrize("code", [503, 500])
def test_stop_busy_with_existing_receipt_switches_to_get_without_duplicate_post(tmp_path, monkeypatch, code):
    from agent_py_agent.agent.conversation.control_commands import ConversationControlResult
    from agent_py_agent.cli.chat_parts.tui_control_delivery import TuiControlOperationEntry
    from agent_py_agent.tests.test_stop_convergence_state_machine import _reconciler

    calls, events = [], []
    monkeypatch.setattr(gateway_client.time, "sleep", lambda _: None)

    def post(path, body, *, timeout):
        calls.append(path)
        return code, {"operation_id": "op", "effect_outcome": "unknown", "delivery_status": "unknown"}

    def status(operation_id):
        calls.append(operation_id)
        return ConversationControlResult("stop", True, "已停止。", operation_id=operation_id,
                                         control_state="completed", delivery_status="accepted")

    entry = TuiControlOperationEntry("client-stop", "/stop", "stop")
    worker = _reconciler(tmp_path, submit=lambda _: _control(_execution(post).agent, "/stop"),
                         status=status, events=events)
    worker.enqueue(entry)
    worker._reconcile_one(entry)
    monkeypatch.setattr(gateway_client.time, "time", lambda: entry.stop_expires_at + 1)
    worker._reconcile_one(worker._read_entries()[entry.message_id])
    assert calls == ["/client/turn-stop", "op"] and not worker._read_entries()
    assert events[-1] == ("complete", "client-stop", "completed")


@pytest.mark.parametrize(("transport", "raw", "target"), [
    (500, "/stop", "turn"), (502, "/stop", "turn"), (0, "/stop", ""),
    (0, "/stop all", ""), (0, "/stop thread original", ""),
])
def test_expired_stop_cannot_repost_or_block_new(tmp_path, monkeypatch, transport, raw, target):
    from agent_py_agent.agent.gateway_parts import stop_convergence
    from agent_py_agent.cli.chat_parts import tui_control_delivery as delivery
    from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime

    posts, lines = [], []
    start = gateway_client.time.time()
    now = start
    monkeypatch.setattr(gateway_client.time, "time", lambda: now)
    monkeypatch.setattr(gateway_client.time, "sleep", lambda _: None)
    monkeypatch.setattr(delivery.TuiControlOperationReconciler, "_ensure_worker_started", lambda _: None)

    def post(path, payload, *, timeout):
        posts.append((path, payload["message_id"] if path != "/control" else payload["metadata"]["message_id"]))
        if path == "/control":
            return 200, {"control_state": "completed", "ok": True, "message": "新会话已创建。"}
        if now > start and not transport:
            return 202, {"control_state": "stop_convergence_pending", "operation_id": "wrong-turn"}
        return transport, {"error_code": "OSError", "effect_outcome": "not_started"} if transport else {}

    def reopen():
        runtime = TuiRuntime("session")
        monkeypatch.setattr(runtime, "write_console", lines.append)
        return tui_actions._ensure_control_operation_reconciler(SimpleNamespace(
            tui_runtime=runtime, agent=_execution(post).agent, use_gateway=True,
            paths=SimpleNamespace(root=tmp_path), current_session_id="session", stop_event=None,
        ))

    first = reopen()
    stop = delivery.TuiControlOperationEntry("old", raw, "stop", expected_turn_id=target)
    first.enqueue(stop)
    first.enqueue(delivery.TuiControlOperationEntry("new", "/new", "new"))
    first._reconcile_one(stop)
    assert posts and not lines
    before = list(posts)
    now += stop_convergence.STOP_CONVERGENCE_DEADLINE_SECONDS
    second = reopen()
    second._reconcile_one(stop)
    first._reconcile_one(stop)
    assert posts == before
    assert len(lines) == 1 and "网关" in lines[0] and "停止" in lines[0] and "决定" in lines[0]
    assert ("没有停止任何任务" if transport else "无法确定") in lines[0]
    next_row, = delivery._lane_entries(second._read_entries(), False)
    assert next_row.message_id == "new"
    second._reconcile_one(next_row)
    assert posts[-1] == ("/control", "new") and not second._read_entries()


def test_real_500_after_stop_commit_keeps_original_status_reference(gateway, monkeypatch):
    from agent_py_agent.agent.gateway_parts import control_service

    client = _real_client(gateway)
    _queued(gateway, _thread(gateway), "bound-before-500")
    execute = control_service.execute_client_turn_stop
    operations = []

    def fail_after_commit(*args):
        operations.append(execute(*args).operation_id)
        raise OSError("response unavailable")

    monkeypatch.setattr(control_service, "execute_client_turn_stop", fail_after_commit)
    result = _control(client, "/stop", "bound-stop")
    assert result.operation_id and operations == [result.operation_id]
    execution = control_runtime.ChatControlExecution(
        client, True, control_runtime.ChatControlState(False, 0, "", 0.0, "c-1"))
    assert control_runtime.request_gateway_control_status(execution, result.operation_id).control_state == "completed"


def test_stop_retry_budget_ends_inside_the_last_transport_round(monkeypatch):
    from dataclasses import replace

    now = 1000.0
    waits, attempts = [], []
    monkeypatch.setattr(gateway_client.time, "time", lambda: now)
    monkeypatch.setattr(gateway_client.time, "monotonic", lambda: now)
    monkeypatch.setattr(gateway_client.time, "sleep", waits.append)

    def post(path, payload, *, timeout):
        attempts.append(timeout)
        return 503, {"effect_outcome": "not_started"}

    execution = replace(_execution(post), stop_expires_at=now + 0.15)
    result = control_runtime.execute_chat_control(execution, parse_conversation_control("/stop"), message_id="last")
    assert result.control_state == "transport_unknown"
    assert not waits and attempts == [pytest.approx(0.15)]


def test_new_pressure_does_not_hold_stop_and_shows_reason(tmp_path, monkeypatch):
    from agent_py_agent.cli.chat_parts import tui_control_delivery as delivery
    from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime

    start = now = gateway_client.time.time()
    monkeypatch.setattr(gateway_client.time, "time", lambda: now)
    monkeypatch.setattr(delivery.TuiControlOperationReconciler, "_ensure_worker_started", lambda _: None)
    runtime = TuiRuntime("session")
    stops, notices = [], []
    monkeypatch.setattr(runtime, "set_notice", lambda message, **kwargs: notices.append(message))
    reason = "本地读写资源暂时不足，本次操作尚未生效。系统将自动重试。"

    def post(path, body, *, timeout):
        if path == "/client/turn-stop":
            stops.append(now - start)
            return 200, {"ok": True, "kind": "stop", "control_state": "completed", "message": "已停止。"}
        if now - start < 150:
            return 503, {"ok": False, "kind": "new", "control_state": "prepared", "delivery_status": "rejected",
                         "error_code": "GATEWAY_CONTROL_IO_BUSY", "message": reason,
                         "details": {"effect_outcome": "not_started", "retryable": True}}
        return 200, {"ok": True, "control_state": "completed", "message": "新会话已创建。"}

    worker = tui_actions._ensure_control_operation_reconciler(SimpleNamespace(
        tui_runtime=runtime, agent=_execution(post).agent, use_gateway=True,
        paths=SimpleNamespace(root=tmp_path), current_session_id="session", stop_event=None,
    ))
    worker.enqueue(delivery.TuiControlOperationEntry("prior", "/new", "new"))
    for second in range(160):
        now = start + second
        if second == 2:
            worker.enqueue(delivery.TuiControlOperationEntry("stop", "/stop", "stop", expected_turn_id="original"))
        for row in delivery._lane_entries(worker._read_entries(), False):
            if row.next_attempt_at <= now:
                worker._reconcile_one(row)
    assert stops == [2] and not worker._read_entries()
    assert notices.count(reason) == 1


def test_bound_stop_status_unreadable_until_expiry(tmp_path, monkeypatch):
    from agent_py_agent.cli.chat_parts.tui_control_delivery import TuiControlOperationEntry
    from agent_py_agent.tests.test_stop_convergence_state_machine import _reconciler

    calls, results = [], []
    execution = _execution(lambda *_args, **_kwargs: pytest.fail("不得重投已绑定的停止"))

    def get(path, **kwargs):
        calls.append(path)
        return 503, {"error_code": "CONTROL_OPERATION_RECEIPT_CORRUPT"}

    execution.agent.get_gateway_json = get
    worker = _reconciler(tmp_path, submit=pytest.fail, events=[],
                         status=lambda op: control_runtime.request_gateway_control_status(execution, op))
    worker.on_terminal_unknown = lambda entry, result: results.append(result)
    end = gateway_client.time.time() + 120
    row = TuiControlOperationEntry("stop", "/stop", "stop", operation_id="original", stop_expires_at=end)
    worker.enqueue(row)
    worker._reconcile_one(row)
    assert worker._read_entries() and not results
    monkeypatch.setattr(gateway_client.time, "time", lambda: end)
    worker._reconcile_one(worker._read_entries()["stop"])
    assert not worker._read_entries() and calls == ["/control-status/original"] * 2
    result, = results
    assert result.control_state == "terminal_unknown" and result.operation_id == "original"
    assert "无法确认" in result.message and "再决定是否重新停止" in result.message
