"""真实 HTTP stop、按 owner 分库的执行树和本机慢 SSE；不依赖外部模型。"""
import select
import socket
import threading
import time
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core import tool_model_generation as generation
from agent_py_agent.agent.backends import ModelResponse, gateway_helpers
from agent_py_agent.agent.backends.gateway_helpers import GatewayRequest, post_stream
from agent_py_agent.agent.conversation.auxiliary_model_call import (
    AuxiliaryModelCallRequest,
    generate_auxiliary_model_response,
)
from agent_py_agent.agent.gateway_parts import control_operation_service as operations
from agent_py_agent.agent.gateway_parts import http_lanes, request_worker
from agent_py_agent.agent.gateway_parts.control_service import GatewayControlScope
from agent_py_agent.agent.gateway_parts.io import read_json_file
from agent_py_agent.agent.gateway_parts.queue_service import claim_request
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.tests.test_r4_stop_backend_send import _call, _runner
from agent_py_agent.tests.test_r4_stop_prepared_recovery import _bind_run
from agent_py_agent.tests.test_tool_model_generation import _tool_loop_params
from agent_py_agent.tests.test_wave_e_gateway_control import _post, _queue_for_thread
from agent_py_agent.tests.test_wave_e_gateway_control import gateway as gateway


def _until(predicate, *, timeout=5):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.01)
    return predicate()


@pytest.fixture
def provider():
    active, closed, opened = {}, {}, []

    class SlowSSE(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            label = self.path.rsplit("/", 1)[-1]
            opened.append(label)
            if label == "retry":
                self.send_response(503)
                self.send_header("Retry-After", "4")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            try:
                for _ in range(300):
                    self.wfile.write(b'data: {"token":"x"}\n\n')
                    active[label] = self.connection
                    # 即使下一帧要很久才来，也只以服务端看到的 EOF 为准。
                    interval = 60 if label == "quiet" else 0.2
                    if select.select([self.connection], [], [], interval)[0] and not self.connection.recv(1):
                        closed[label] = time.monotonic()
                        return
            except (BrokenPipeError, ConnectionResetError):
                closed[label] = time.monotonic()

    with ThreadingHTTPServer(("127.0.0.1", 0), SlowSSE) as server:
        listener = threading.Thread(target=server.serve_forever, args=(0.02,))
        listener.start()
        try:
            yield SimpleNamespace(url=f"http://127.0.0.1:{server.server_port}", active=active, closed=closed,
                                  opened=opened)
        finally:
            server.shutdown()
            listener.join(2)


def _release_connections(provider):
    for connection in tuple(provider.active.values()):
        try:
            connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


def _owner_thread(gateway, channel):
    user = "wave-user" if channel == "feishu" else "local-agent"
    base = gateway[0]
    owner = (request_worker._owner_pool(base).get(OwnerIdentity.provider_user(channel, user))
             if channel == "feishu" else base)
    thread = owner.conversation_store.threads.get_or_create({
        "channel": channel, "channel_conversation_id": "wave-session", "channel_user_id": user,
        "canonical_user_id": user, "owner_id": owner.home_paths.owner_id,
        "owner_home": str(owner.home_paths.owner_home_dir),
    })
    return owner, thread


def _model_agent(owner, provider, label):
    def send(prompt, **kwargs):
        post_stream(GatewayRequest(api_base=provider.url, api_key="synthetic", path="/" + label,
                                   payload={"stream": True}, headers={}, timeout=65, max_retries=1))
        return ModelResponse(backend="echo", text="unexpected")

    return SimpleNamespace(backend=SimpleNamespace(name="echo", generate=send), subagents=owner.subagents,
                            conversation_store=owner.conversation_store, config=SimpleNamespace(request_timeout=70))


def _generate(owner, provider, run, attempt, label, *, auxiliary=False):
    agent = _model_agent(owner, provider, label)
    if auxiliary:
        return generate_auxiliary_model_response(AuxiliaryModelCallRequest(agent, label, run_id=run, attempt_id=attempt))
    params = replace(_tool_loop_params(), run_id=run, attempt_id=attempt, request_id=run)
    return generation.generate_model_response(generation.ModelGenerateParams(agent, params, label, 1))


@pytest.mark.parametrize("channel", ["local", "feishu"])
def test_stop_closes_running_main_and_child_streams(gateway, provider, channel):
    owner, thread = _owner_thread(gateway, channel)
    pending = _queue_for_thread(gateway, channel, thread.thread_id, "active")
    claim = claim_request(gateway[1], pending)
    repo, main = _bind_run(owner, claim, thread)
    manager = owner.subagents
    child = manager.create_run(goal="child", parent_id="main", root_id="main", depth=1)
    attempt = manager.lifecycle.prepare_runner_attempt(child.id).runner_active_attempt_id
    calls = {"main": ("main", main["attempt_id"]), "child": (child.id, attempt)}
    outcomes = {}

    def invoke(label):
        try:
            outcomes[label] = _generate(owner, provider, *calls[label], label)
        except Exception as exc:
            outcomes[label] = exc

    workers = [threading.Thread(target=invoke, args=(label,)) for label in calls]
    for worker in workers:
        worker.start()
    try:
        assert _until(lambda: len(provider.active) == 2 or outcomes), outcomes
        assert not outcomes, (list(provider.opened), dict(provider.closed), dict(outcomes))
        start = time.monotonic()
        code, reply = _post(gateway, channel, "/client/turn-stop", {"message_id": "stop-model"})
        assert code in {200, 202}, reply
        assert repo.runner_attempt_stop_status(*calls["main"])["stop_requested"], reply
        assert repo.runner_attempt_stop_status(*calls["child"])["stop_requested"], reply
        assert _until(lambda: len(provider.closed) == 2, timeout=2), provider.closed
        delays = {label: end - start for label, end in provider.closed.items()}
        print(channel, "stop to EOF (s)", delays)
        assert min(delays.values()) >= 0 and max(delays.values()) < 2
        assert _until(lambda: len(outcomes) == 2)
        assert all(isinstance(exc, InterruptedError) for exc in outcomes.values()), outcomes
        assert sorted(provider.opened) == ["child", "main"]
    finally:
        _release_connections(provider)
        for worker in workers:
            worker.join(3)
            assert not worker.is_alive()


@pytest.mark.parametrize("route,key", [("/client/turn-stop", ""), ("/control", "command"), ("/ask", "goal")])
def test_feishu_stop_waits_past_ordinary_http_lock_budget(gateway, monkeypatch, route, key):
    _, thread = _owner_thread(gateway, "feishu")
    queued = _queue_for_thread(gateway, "feishu", thread.thread_id, "queued")
    metadata = {"message_id": "delayed-stop"}
    scope = GatewayControlScope("wave-user", "feishu", "wave-session", metadata=metadata)
    operation_id = operations.gateway_control_operation_id(scope)
    monkeypatch.setattr(http_lanes, "HTTP_REQUEST_DEADLINE_SECONDS", 0.15)
    replies = []
    body = {key: "/stop", "metadata": metadata} if key else metadata
    worker = threading.Thread(target=lambda: replies.append(_post(gateway, "feishu", route, body)))
    with operations.gateway_control_operation_transition(gateway[1], operation_id):
        worker.start()
        worker.join(0.45)
    worker.join(5)
    assert replies, "等待中的停止未返回"
    code, result = replies[0]
    assert code in {200, 202} and result.get("error_code") != "GATEWAY_LOCK_BUSY", result
    assert result["operation_id"] == operation_id
    # 此宿主只启动了 HTTP。锁释放后按原义务推进，队列清空才检查实际终态。
    assert operations.drain_stop_obligations(gateway[0], gateway[1]) is None
    assert read_json_file(gateway[1].terminal / queued.name)["terminal_response"]["status"] == "cancelled"


@pytest.mark.parametrize("mode", ["quiet", "retry"])
def test_fence_aborts_blocked_read_or_backoff_and_prevents_late_dispatch(gateway, provider, monkeypatch, mode):
    owner, thread = _owner_thread(gateway, "feishu")
    pending = _queue_for_thread(gateway, "feishu", thread.thread_id, "long-call")
    repo, main = _bind_run(owner, claim_request(gateway[1], pending), thread)
    entered, outcomes = [], []
    original = gateway_helpers._provider_retry_wait

    def wait(seconds):
        entered.append(seconds)
        original(seconds)

    monkeypatch.setattr(gateway_helpers, "_provider_retry_wait", wait)

    def invoke():
        try:
            outcomes.append(_generate(owner, provider, "main", main["attempt_id"], mode, auxiliary=mode == "quiet"))
        except Exception as exc:
            outcomes.append(exc)

    worker = threading.Thread(target=invoke)
    worker.start()
    try:
        assert _until(lambda: entered or provider.active or outcomes)
        assert not outcomes, outcomes
        if mode == "retry":
            assert entered == [4]
        start = time.monotonic()
        code, result = _post(gateway, "feishu", "/ask", {"goal": "/stop", "metadata": {"message_id": "stop-wait"}})
        assert code in {200, 202} and result["operation_id"], result
        assert repo.runner_attempt_stop_status("main", main["attempt_id"])["stop_requested"]
        worker.join(2)
        assert not worker.is_alive() and isinstance(outcomes[0], InterruptedError), outcomes
        assert time.monotonic() - start < 2
        if mode == "quiet":
            assert _until(lambda: mode in provider.closed)
            assert 0 <= provider.closed[mode] - start < 2
        with pytest.raises(InterruptedError):
            _generate(owner, provider, "main", main["attempt_id"], "late")
        assert provider.opened == [mode]
    finally:
        _release_connections(provider)
        worker.join(5)
        assert not worker.is_alive()


def test_accepted_stop_with_busy_exit_proof_hands_original_receipt_to_watcher(gateway, monkeypatch):
    from agent_py_agent.agent.gateway_parts.io import GatewayLockDeadlineExpired

    _, thread = _owner_thread(gateway, "feishu")
    pending = _queue_for_thread(gateway, "feishu", thread.thread_id, "proof")
    body = {"goal": "/stop", "metadata": {"message_id": "slow-proof"}}

    def unavailable(*args, **kwargs):
        raise GatewayLockDeadlineExpired()

    with monkeypatch.context() as patch:
        patch.setattr(operations, "_settle_and_evaluate_stop", unavailable)
        code, reply = _post(gateway, "feishu", "/ask", body)
    assert code == 202 and reply["control_state"] in {"executing", "stop_convergence_pending"}, reply
    assert reply["operation_id"] == reply["receipt_id"] and "停止" in reply["message"]
    assert reply.get("error_code") != "GATEWAY_LOCK_BUSY"
    operations.drain_stop_obligations(gateway[0], gateway[1])
    settled = operations.read_gateway_control_operation(gateway[1], reply["operation_id"])
    assert settled.state == "completed"
    assert read_json_file(gateway[1].terminal / pending.name)["terminal_response"]["status"] == "cancelled"


def test_stop_interrupts_only_the_selected_task_of_one_owner(gateway, provider):
    owner, _ = _owner_thread(gateway, "feishu")
    repo = owner.subagents.runtime_db
    runners = {label: _runner(owner, label) for label in ("first", "second")}
    results = {}

    def invoke(label):
        try:
            results[label] = _call(_model_agent(owner, provider, label), runners[label], parked=False)
        except Exception as exc:
            results[label] = exc

    workers = [threading.Thread(target=invoke, args=(label,)) for label in runners]
    for worker in workers:
        worker.start()
    try:
        assert _until(lambda: len(provider.active) == 2 or results) and not results, results
        for label in runners:
            assert repo.publish_thread_stop([runners[label][0]], f"stop-{label}")
            assert _until(lambda: label in provider.closed and label in results, timeout=2), results
            assert isinstance(results[label], InterruptedError), results
            if label == "first":
                assert "second" not in provider.closed and "second" not in results
        assert sorted(provider.opened) == ["first", "second"]
    finally:
        _release_connections(provider)
        for worker in workers:
            worker.join(3)
            assert not worker.is_alive()


@pytest.mark.parametrize("channel", ["local", "feishu"])
def test_stop_closes_actual_compact_summary_streams(gateway, provider, channel):
    from agent_py_agent.agent.conversation import compact
    from agent_py_agent.agent.runtime_context import RunScope, RunScopeBinding, bind_run_scope

    owner, thread = _owner_thread(gateway, channel)
    pending = _queue_for_thread(gateway, channel, thread.thread_id, "compact-turn")
    _, main = _bind_run(owner, claim_request(gateway[1], pending), thread)
    manager = owner.subagents
    child = manager.create_run(goal="child", parent_id="main", root_id="main", depth=1)
    child_attempt = manager.lifecycle.prepare_runner_attempt(child.id).runner_active_attempt_id
    outcomes = {}

    def invoke(label, run, attempt):
        agent = _model_agent(owner, provider, label)
        agent.config = owner.config
        scope = RunScopeBinding(RunScope(run_id=run, attempt_id=attempt), is_subagent=label == "child")
        try:
            with bind_run_scope(agent, scope):
                call = compact._CompactSummaryCall(request_id=pending.stem, run_id=run, thread_id=thread.thread_id)
                outcomes[label] = compact._summarize_once(agent, "synthetic", {}, (), call=call)
        except Exception as exc:
            outcomes[label] = exc

    workers = [threading.Thread(target=invoke, args=args) for args in (
        ("main", "main", main["attempt_id"]), ("child", child.id, child_attempt))]
    for worker in workers:
        worker.start()
    try:
        assert _until(lambda: len(provider.active) == 2 or outcomes) and not outcomes, outcomes
        start = time.monotonic()
        code, reply = _post(gateway, channel, "/client/turn-stop", {"message_id": "stop-compact"})
        assert code in {200, 202}, reply
        assert _until(lambda: len(provider.closed) == 2, timeout=2), provider.closed
        delays = {label: end - start for label, end in provider.closed.items()}
        print(channel, "compact stop to EOF (s)", delays)
        assert min(delays.values()) >= 0 and max(delays.values()) < 2
        assert _until(lambda: len(outcomes) == 2)
        assert all(isinstance(exc, InterruptedError) for exc in outcomes.values()), outcomes
        assert sorted(provider.opened) == ["child", "main"]
    finally:
        _release_connections(provider)
        for worker in workers:
            worker.join(3)
            assert not worker.is_alive()


@pytest.fixture
def two_stop_workers(monkeypatch):
    monkeypatch.setattr(http_lanes, "http_stop_lane_workers", lambda: 2)


@pytest.mark.usefixtures("two_stop_workers")
def test_stop_pool_hands_off_before_unlock_and_preserves_original_generation(gateway, monkeypatch):
    from contextlib import ExitStack

    from agent_py_agent.agent.gateway_parts import stop_convergence

    _, paths, server = gateway
    assert server.server._lanes._lane_executors["stop"]._max_workers == 2
    _, thread = _owner_thread(gateway, "feishu")
    original = _queue_for_thread(gateway, "feishu", thread.thread_id, "original")
    # 短预算只施加于被测停止请求。两次普通 /ask 要完成真实入队，才能检验原代和后继。
    ordinary_deadline = http_lanes.HTTP_REQUEST_DEADLINE_SECONDS
    monkeypatch.setattr(http_lanes, "HTTP_REQUEST_DEADLINE_SECONDS", 0.15)
    replies = {}

    def stop(message, conversation):
        replies[message] = _post(gateway, "feishu", "/client/turn-stop",
                                 {"message_id": message}, conversation=conversation)

    workers, ids = [], []
    try:
        with ExitStack() as stack:
            for message in ("first", "second"):
                scope = GatewayControlScope("wave-user", "feishu", "wave-session", metadata={"message_id": message})
                ids.append(operations.gateway_control_operation_id(scope))
                assert stack.enter_context(operations.try_gateway_control_operation_transition(paths, ids[-1]))
            for message in ("first", "second"):
                workers.append(threading.Thread(target=stop, args=(message, "wave-session")))
                workers[-1].start()
            # 两把操作锁保持占用。应能在解锁之前交接两份原代义务、释放两个 HTTP 工位。
            assert _until(lambda: set(ids) <= set(stop_convergence.due_stop_obligations(paths)[0]))
            workers.append(threading.Thread(target=stop, args=("independent", "unrelated")))
            workers[-1].start()
            budget = stop_convergence.STOP_FIRST_CONVERGENCE_WAIT_SECONDS + operations._STOP_RESPONSE_MARGIN_SECONDS
            workers[-1].join(budget)
            assert "independent" in replies and replies["independent"][0] in {200, 202}, replies
            for worker in workers[:2]:
                worker.join(0.3)
            for message, operation_id in zip(("first", "second"), ids, strict=True):
                code, reply = replies[message]
                assert code == 202 and reply["operation_id"] == operation_id and "正在停止" in reply["message"], reply
                receipt = operations.read_gateway_control_operation(paths, operation_id, read_only=True)
                assert original.stem in receipt.stop_manifest["stop_requests"]
            with monkeypatch.context() as ordinary:
                ordinary.setattr(http_lanes, "HTTP_REQUEST_DEADLINE_SECONDS", ordinary_deadline)
                successor = _queue_for_thread(gateway, "feishu", thread.thread_id, "successor")
            code, replay = _post(gateway, "feishu", "/client/turn-stop", {"message_id": "first"})
            assert code == 202 and replay["operation_id"] == ids[0], replay
            code, conflict = _post(gateway, "feishu", "/client/turn-stop", {"message_id": "first", "scope": "session"})
            assert code == 409 and conflict["error_code"] == "IDEMPOTENCY_CONFLICT"
    finally:
        for worker in workers:
            worker.join(4)
    operations.drain_stop_obligations(gateway[0], paths)
    assert read_json_file(paths.terminal / original.name)["terminal_response"]["status"] == "cancelled"
    assert successor.exists() and not read_json_file(successor).get("cancel_requested")


@pytest.mark.parametrize("content", ["/stop", "/stop all"])
def test_feishu_stop_escapes_expired_ask_queue(gateway, tmp_path, monkeypatch, content):
    from agent_py_agent.agent.adapter.manager import ChannelManager, configure_gateway_client
    from agent_py_agent.agent.adapter.protocol import IncomingMessage

    agent, paths, server = gateway
    _, thread = _owner_thread(gateway, "feishu")
    queued = _queue_for_thread(gateway, "feishu", thread.thread_id, "queued")
    manager = ChannelManager(server.server.server_address[1], delivery_state_dir=tmp_path / "delivery")
    configure_gateway_client(manager, agent)
    lanes = server.server._lanes
    run = lanes._run_ticket

    def backlog(ticket):
        # 只模拟排队时间；真实路由、票据过期、鉴权、控制回执与取消路径不替换。
        ticket.enqueued_at -= lanes.queue_timeout_seconds + 1
        return run(ticket)

    monkeypatch.setattr(lanes, "_run_ticket", backlog)
    msg = IncomingMessage(channel="feishu", user_id="wave-user", conversation_id="wave-session",
                          message_id="stop-over-backlog", content=content,
                          metadata={"feishu_chat_type": "p2p", "feishu_chat_id": "wave-session"})
    assert _post(gateway, "feishu", "/ask", {"goal": "ordinary"})[0] == 503
    reply = manager._submit_gateway_ask(msg)
    assert reply.kind == "stop" and reply.operation_id, reply
    receipt = operations.read_gateway_control_operation(paths, reply.operation_id)
    assert receipt.channel_chat_type == "p2p" and receipt.channel_chat_id == "wave-session"
    assert receipt.stop_scope == ("session" if content == "/stop all" else "")
    assert read_json_file(paths.terminal / queued.name)["terminal_response"]["status"] == "cancelled"


def test_auxiliary_fence_does_not_pin_idle_connection_during_stream(gateway):
    from agent_py_agent.agent.io.sqlite_scope import (
        current_connection_scope,
        sqlite_connection_scope,
    )

    owner, _ = _owner_thread(gateway, "feishu")
    agent = _model_agent(owner, None, "aux")
    observed = []
    with sqlite_connection_scope(enabled=True):
        outer = current_connection_scope()

        def send(prompt, **kwargs):
            observed.append(len(outer.entries))
            return ModelResponse(backend="echo", text="done")

        agent.backend.generate = send
        generate_auxiliary_model_response(AuxiliaryModelCallRequest(agent, "aux", attempt_id="aux"))
    assert observed == [0]


def test_model_attempt_key_follows_runtime_database_identity(tmp_path):
    from agent_py_agent.agent.runtime_db.operations import _model_attempt_name

    original = tmp_path / "owner"
    original.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(original, target_is_directory=True)
    one = SimpleNamespace(db_path=original / "runtime.sqlite3")
    one.db_path.touch()
    two = SimpleNamespace(db_path=alias / one.db_path.name)
    key = _model_attempt_name(one, "active")
    assert _model_attempt_name(two, "active") == key
    one.db_path.rename(original / "retired")
    one.db_path.touch()
    assert _model_attempt_name(one, "active") != key
