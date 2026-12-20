"""满载业务池和阻塞一般恢复都不能替原 runner 交退出证明或拖住独立 stop 车道。"""
from pathlib import Path
from threading import Event, current_thread

import pytest

from agent_py_agent.agent.agent_core.runner.session_pool import (
    RunnerSessionPoolLease,
    runner_session_lease,
)
from agent_py_agent.agent.gateway_parts import control_operation_service as operations
from agent_py_agent.agent.gateway_parts.io import read_json_file
from agent_py_agent.cli import gateway_loops
from agent_py_agent.cli.models import GatewayRunContext
from agent_py_agent.tests.test_r3_stop_runner_proofs import _hold_pending_write, _queued_child
from agent_py_agent.tests.test_stop_convergence_state_machine import (
    _ALL_PROVEN,
    _receipt_path,
    _request,
    _settled,
    _stop,
)
from agent_py_agent.tests.test_stop_convergence_state_machine import gateway as gateway
from agent_py_agent.tests.test_takeover_p1_gateway_model_wait_wire import _limit_physical_pool


@pytest.mark.parametrize('route', ['/client/turn-stop', '/control', '/ask'])
def test_original_runner_ends_on_stop_lane_while_business_and_recovery_are_blocked(gateway, monkeypatch, route):
    agent, paths, server = gateway
    _limit_physical_pool(monkeypatch)
    context = GatewayRunContext(agent, paths, Path(agent.home_paths.root) / 'config.yaml')
    binding = getattr(context, 'stop_lane_binding', None)
    if binding is not None:
        binding.set_result(server.server._lanes)
    dispatcher = gateway_loops._RequestDispatcher(context, paths)
    business, recovery, release, settled = Event(), Event(), Event(), Event()
    def post():
        if route == '/client/turn-stop':
            return _stop(gateway, 'busy-stop')
        body = {'metadata': {'message_id': 'busy-stop'}, 'command' if route == '/control' else 'goal': '/stop'}
        return _request(gateway, 'POST', route, body)
    frozen_and_delivered = Event()
    writers = []
    write = operations._stop_receipt_write

    def observe_write(paths, receipt):
        value = write(paths, receipt)
        manifest = receipt.stop_manifest or {}
        if (receipt.client_message_id == 'busy-stop' and manifest.get('pending_runner_freeze')
                and (manifest.get('acted') or {}).get('requests') == ['request']
                and not (paths.inbox / 'request.json').exists()
                and (paths.terminal / 'request.json').is_file()
                and read_json_file(paths.terminal / 'request.json').get('terminal_response', {}).get('status') == 'cancelled'):
            frozen_and_delivered.set()
        if receipt.state == 'completed' and receipt.command_kind == 'stop':
            writers.append(current_thread().name)
            settled.set()
        return value

    def hold_business():
        assert current_thread().name.startswith('gw-exec')
        business.set()
        assert release.wait(30)

    def hold_recovery():
        recovery.set()
        assert release.wait(30)
        return None

    monkeypatch.setattr(operations, '_stop_receipt_write', observe_write)
    monkeypatch.setattr(dispatcher, '_drain_deferred_closeouts', hold_recovery)
    busy = dispatcher._executor.submit(hold_business)
    lanes = dispatcher.maintenance_lanes
    try:
        lanes.start()
        assert business.wait(5) and recovery.wait(5) and dispatcher._executor._max_workers == 1
        _, child = _queued_child(gateway)
        manager = agent.subagents
        attempt = manager.lifecycle.prepare_runner_attempt(child.id).runner_active_attempt_id
        with runner_session_lease(RunnerSessionPoolLease(manager, child.id, attempt_id=attempt)) as session:
            with _hold_pending_write(manager, child, monkeypatch):
                code, reply = post()
                assert code == 202 and reply['control_state'] in {'prepared', 'executing', 'stop_convergence_pending'}, reply
                operation_id = reply['operation_id']
                path = _receipt_path(gateway, operation_id)
                assert operation_id and read_json_file(path)['operation_id'] == operation_id
                assert frozen_and_delivered.wait(5), '原排队请求尚未实际取消，或未留下待采的 runner 快照'
                stored = read_json_file(path)
                assert stored['client_message_id'] == 'busy-stop' and stored['operation_id'] == operation_id
                assert stored['stop_manifest']['pending_runner_freeze']
                assert stored['stop_manifest']['acted']['requests'] == ['request']
                assert _settled(gateway, paths.inbox / 'request.json') and not settled.is_set()
        assert settled.wait(8), '原停止回执仍被一般恢复或业务执行阻塞'
        assert not release.is_set() and not busy.done()
        assert writers and all(name.startswith('gateway-http-stop') for name in writers)
        receipt = read_json_file(path)
        assert ['request', child.id, attempt, session['session_id']] in receipt['stop_manifest']['runner_refs']
        assert receipt['result']['details']['convergence']['proofs'] == _ALL_PROVEN
        status, replay = _request(gateway, 'GET', f'/control-status/{operation_id}')
        assert status == 200 and replay['control_state'] == 'completed'
        again, same = post()
        assert again == 200 and same['operation_id'] == operation_id
        assert len(writers) == 1
    finally:
        release.set()
        lanes.stop(5)
        busy.result(5)
        dispatcher.shutdown()


def _feishu_batch(agent, paths, server, scopes, tmp_path, monkeypatch):
    import time
    from collections import Counter

    from agent_py_agent.agent.adapter.manager import ChannelManager, configure_gateway_client
    from agent_py_agent.agent.adapter.protocol import IncomingMessage
    from agent_py_agent.agent.gateway_parts import request_worker
    from agent_py_agent.tests.test_adapter_ingress import _register_dummy

    manager = ChannelManager(server.server.server_address[1], delivery_state_dir=tmp_path / "delivery",
                             delivery_poll_interval=0.05)
    configure_gateway_client(manager, agent)
    adapter = _register_dummy(manager)
    adapter.start()
    submissions, replies = {}, []
    submit = manager._submit_gateway_payload
    send = manager._send_gateway_reply

    def measured_submit(payload, msg):
        start = time.monotonic()
        result = submit(payload, msg)
        submissions[msg.message_id] = (start, time.monotonic(), result.operation_id)
        return result

    def record_reply(msg, *args, **kwargs):
        sent = send(msg, *args, **kwargs)
        if sent:
            replies.append(msg.message_id)
        return sent

    monkeypatch.setattr(manager, "_submit_gateway_payload", measured_submit)
    monkeypatch.setattr(manager, "_send_gateway_reply", record_reply)
    # 让所有会话先持久入队，再同时开放调度，不让顺序构造消息的时间掩盖跨会话串行。
    pending = {}
    for scope, owner, path in scopes:
        chat = scope.conversation_id
        msg = IncomingMessage(channel="feishu", user_id=scope.user_id, content="/stop",
                              message_id=f"stop-{path.stem}", conversation_id=chat, timestamp=time.time(),
                              metadata={"feishu_chat_type": "group", "feishu_chat_id": chat})
        assert manager.route_message(msg)
        pending[path] = owner

    start = time.monotonic()
    manager._delivery_worker.start()
    try:
        while pending or len(replies) < len(scopes):
            assert time.monotonic() - start < 60, (len(pending), len(submissions), len(replies))
            for path, owner in list(pending.items()):
                if read_json_file(path).get("cancel_requested"):
                    request_worker._finish_claimed_gateway_request(
                        paths, path, path.stem, {"id": path.stem, "status": "interrupted", "ok": False, "response": "已中断"},
                        conversation_store=owner.conversation_store, execution_agent=owner,
                    )
                    del pending[path]
            operations.drain_stop_obligations(agent, paths)
            time.sleep(0.01)
        elapsed = time.monotonic() - start
    finally:
        manager._delivery_worker.stop()
        adapter.stop()
    expected = [f"stop-{path.stem}" for _, _, path in scopes]
    assert Counter(replies) == Counter(expected)
    assert len(adapter._send_calls) == len(expected)
    for _, _, path in scopes:
        receipt = operations.read_gateway_control_operation(paths, submissions[f"stop-{path.stem}"][2])
        assert receipt.state == "completed" and receipt.stop_manifest["acted"]["requests"] == [path.stem]
        assert receipt.result["details"]["convergence"]["proofs"] == _ALL_PROVEN
    spans = list(submissions.values())
    peak = max(sum(a <= t < b for a, b, _ in spans) for t, _, _ in spans)
    print(f"feishu stops={len(replies)} elapsed={elapsed:.3f}s peak_ask={peak}")
    assert peak > 1


@pytest.mark.parametrize("feishu_ingress", [False, True], ids=["turn-stop", "feishu-ingress"])
def test_simultaneous_turn_stops_survive_queue_wait_and_settle_original_turns(tmp_path, monkeypatch, feishu_ingress):
    import json
    import time
    from contextlib import ExitStack, closing
    from http.client import HTTPConnection

    from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
    from agent_py_agent.agent.agent_core.runtime_mixin import _bind_main_agent_authority
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.gateway_parts import control_service, request_worker, stop_convergence
    from agent_py_agent.agent.gateway_parts.client_credentials import GatewayClientCredentials
    from agent_py_agent.agent.gateway_parts.http_service import (
        GatewayHTTPServer,
        GatewayHTTPServerParams,
    )
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths
    from agent_py_agent.agent.gateway_parts.queue_service import (
        claim_request,
        ensure_gateway_folders,
    )
    from agent_py_agent.agent.gateway_parts.request_binding import GatewayTaskBindingWriter
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.tests.test_s1w1_http_lanes import eventually
    from agent_py_agent.tests.test_s5_1_status_active_index import _drain

    agent = SimpleAgent(AgentConfig(
        model_backend="echo", my_agent_home=str(tmp_path / "home"), gateway_per_user_owner_scoping=True,
    ), tmp_path)
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    server = GatewayHTTPServer(0, paths, params=GatewayHTTPServerParams(agent=agent))

    def admit(i):
        channel = "feishu" if feishu_ingress or i % 2 else "chat"
        chat = f"oc_chat_{i}" if feishu_ingress else f"session-{i}"
        metadata = {"channel_chat_type": "group", "channel_chat_id": chat} if feishu_ingress else {}
        scope = control_service.GatewayControlScope("ou_tester" if feishu_ingress else "tester", channel, chat, metadata)
        owner = control_service.resolve_gateway_scope_agent(agent, scope)
        assert (owner is agent) == (channel == "chat")
        with closing(HTTPConnection(*server.server.server_address, timeout=10)) as client:
            client.request("POST", "/ask", json.dumps({
                "goal": "queued turn", "conversation_id": scope.conversation_id,
                "delivery_intent": "queue", "metadata": {**metadata, "message_id": f"ask-{i}"},
            }), {**headers, "X-User-Id": scope.user_id, "X-Channel": channel, "Content-Type": "application/json"})
            with client.getresponse() as response:
                reply = json.loads(response.read())
                assert response.status == 202, reply
        key = reply["request_id"]
        claim = claim_request(paths, paths.inbox / f"{key}.json")
        assert claim is not None
        thread = owner.conversation_store.threads.get_or_create(read_json_file(claim.path)["conversation"])
        writer = GatewayTaskBindingWriter(claim.path, key, execution_attempt_id=claim.execution_attempt_id)
        assert writer.bind_conversation_claim(thread.thread_id)
        assert owner.conversation_store.claims.acquire({
            "thread_id": thread.thread_id, "task_id": f"gateway:{key}", "reason": "gateway_foreground_turn",
        })
        _bind_main_agent_authority(owner, RunParams(
            request_id=key, run_id=key, task_id=key, task_attributes={"conversation_thread_id": thread.thread_id},
            conversation_task_binding_callback=writer,
        ))
        return scope, owner, claim.path

    with ExitStack() as stack:
        server.start()
        stack.callback(server.stop)
        headers = GatewayClientCredentials(agent.home_paths.root).headers()
        scopes = [admit(i) for i in range(42)]
        _drain(paths)
        stack.callback(stop_convergence.register_stop_obligation_waker(paths, lambda: None))
        finish = server.server._finish_http_request
        tickets = []

        def timed(request, address):
            start = time.monotonic()
            try:
                return finish(request, address)
            finally:
                tickets.append((current_thread().name, round((time.monotonic() - start) * 1000, 2)))

        monkeypatch.setattr(server.server, "_finish_http_request", timed)
        stack.callback(lambda: print("handler_ms", tickets))
        if feishu_ingress:
            _feishu_batch(agent, paths, server, scopes, tmp_path, monkeypatch)
            return
        router = server.server._lanes
        run = router._run_ticket
        workers = router._stop_executor._max_workers
        clients = []

        def delayed(ticket):
            if ticket.lane == "stop":
                ticket.enqueued_at -= router.queue_timeout_seconds + 1
            run(ticket)

        # 先发齐请求头，首批 worker 等正文，其余连接同时排队。用票据时间复现慢出队。
        for scope, _, path in scopes:
            client = HTTPConnection(*server.server.server_address, timeout=30)
            stack.callback(client.close)
            data = json.dumps({"message_id": f"stop-{path.stem}", "expected_turn_id": path.stem,
                               "scope": "thread", "conversation_id": scope.conversation_id}).encode()
            client.putrequest("POST", "/client/turn-stop")
            for key, value in {**headers, "X-User-Id": scope.user_id, "X-Channel": scope.channel,
                               "Content-Type": "application/json", "Content-Length": str(len(data))}.items():
                client.putheader(key, value)
            client.endheaders()
            clients.append((client, data))
            if len(clients) == workers:
                eventually(lambda: len(router._stop_executor._threads) == workers, timeout=5)
                monkeypatch.setattr(router, "_run_ticket", delayed)
        eventually(lambda: router._stop_executor._work_queue.qsize() == len(scopes) - workers, timeout=5)
        for client, data in clients:
            client.send(data)
        operations_by_request = {}
        for (client, _), (_, _, path) in zip(clients, scopes, strict=True):
            with client.getresponse() as response:
                body = json.loads(response.read())
                assert response.status in (200, 202), body
            operations_by_request[path.stem] = body["operation_id"]
        assert len(set(operations_by_request.values())) == len(scopes)
        # 冷读磁盘义务，不再发 POST。与飞书一样由原回合在实际收到取消后退出。
        monkeypatch.setattr(stop_convergence, "_INDEXES", {})
        pending = {path: owner for _, owner, path in scopes}
        deadline = time.monotonic() + 30
        while (delay := operations.drain_stop_obligations(agent, paths)) is not None:
            assert time.monotonic() < deadline
            for path, owner in list(pending.items()):
                original = read_json_file(path)
                if "cancel_requested" not in original:
                    continue
                assert original["cancel_requested"] is True
                request_worker._finish_claimed_gateway_request(
                    paths, path, path.stem, {"id": path.stem, "status": "interrupted", "ok": False, "response": "已中断"},
                    conversation_store=owner.conversation_store, execution_agent=owner,
                )
                del pending[path]
            if delay > 0:
                time.sleep(min(delay, 0.1))
        assert not pending
        for key, op in operations_by_request.items():
            receipt = operations.read_gateway_control_operation(paths, op)
            assert receipt.state == "completed" and receipt.expected_turn_id == key, receipt.stop_manifest
            assert receipt.stop_manifest["acted"]["requests"] == [key]
            assert receipt.result["details"]["convergence"]["proofs"] == _ALL_PROVEN
