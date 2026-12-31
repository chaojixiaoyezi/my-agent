"""两种真实 HTTP 信封下，控制回执不依赖子代理、创建锁或物理退出证明。"""
from __future__ import annotations

import json
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from http.client import HTTPConnection
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agent_py_agent.agent.adapter.manager import _gateway_ask_payload
from agent_py_agent.agent.adapter.protocol import IncomingMessage
from agent_py_agent.agent.agent_core.runner.session_pool import (
    RunnerSessionPoolLease,
    runner_session_lease,
)
from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.agent_core.runtime_mixin import _bind_main_agent_authority
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import control_operation_service as operations
from agent_py_agent.agent.gateway_parts import control_service, request_worker, stop_convergence
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.io import read_json_file
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.queue_service import claim_request, ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.request_binding import GatewayTaskBindingWriter
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.subagents import cancellation, cancellation_hosts
from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.cli.gateway_loops import _RequestDispatcher
from agent_py_agent.cli.models import GatewayRunContext


def _running_turn(agent, paths, post, channel, user, number):
    conversation = f"load-{number}"
    scope = control_service.GatewayControlScope(user, channel, conversation)
    owner = control_service.resolve_gateway_scope_agent(agent, scope)
    assert (owner is agent) == (channel == "chat")
    accepted = post("/ask", conversation, {
        "prompt": "核对本地工作记录", "delivery_intent": "queue", "metadata": {"message_id": f"ask-{number}"},
    })
    key = accepted["request_id"]
    claim = claim_request(paths, paths.inbox / f"{key}.json")
    assert claim is not None
    store = owner.conversation_store
    thread = store.threads.get_or_create(read_json_file(claim.path)["conversation"])
    writer = GatewayTaskBindingWriter(claim.path, key, execution_attempt_id=claim.execution_attempt_id)
    assert writer.bind_conversation_claim(thread.thread_id)
    assert store.claims.acquire({
        "thread_id": thread.thread_id, "task_id": f"gateway:{key}", "reason": "gateway_foreground_turn",
    })
    _bind_main_agent_authority(owner, RunParams(
        request_id=key, run_id=key, task_id=key, task_attributes={"conversation_thread_id": thread.thread_id},
        conversation_task_binding_callback=writer,
    ))
    return conversation, owner, claim


def _finish_turn(paths, owner, claim):
    assert read_json_file(claim.path)["cancel_requested"] is True
    request_worker._finish_claimed_gateway_request(
        paths, claim.path, claim.request_id,
        {"id": claim.request_id, "status": "interrupted", "ok": False, "response": "已中断"},
        conversation_store=owner.conversation_store, execution_agent=owner,
        expected_execution_attempt_id=claim.execution_attempt_id, expected_lease_epoch=claim.lease_epoch,
    )


@pytest.mark.timeout(300)
@pytest.mark.parametrize("channel,user", [("chat", "local-agent"), ("feishu", "ou_load")])
def test_stop_returns_before_child_exit_and_retires_workers(tmp_path, monkeypatch, channel, user):
    token = uuid4().hex
    agent = SimpleAgent(AgentConfig(
        my_agent_home=str(tmp_path / "home"), model_backend="echo", gateway_per_user_owner_scoping=True,
        gateway_auth_token=token,
    ), tmp_path)
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    server = GatewayHTTPServer(0, paths, params=GatewayHTTPServerParams(agent=agent))

    def post(route, conversation, body):
        headers = {"X-User-Id": user, "X-Channel": channel, "X-Gateway-Token": token,
                   "X-Conversation-Id": conversation, "Content-Type": "application/json"}
        with closing(HTTPConnection(*server.server.server_address, timeout=60)) as client:
            client.request("POST", route, json.dumps({"conversation_id": conversation, **body}), headers)
            with client.getresponse() as response:
                result = json.loads(response.read())
                assert response.status == 202, (route, conversation, result)
                return result

    def stop(turn):
        conversation, _, claim = turn
        message_id = "stop-" + conversation
        if channel == "feishu":
            body = _gateway_ask_payload(IncomingMessage(
                channel=channel, user_id=user, content="/stop", message_id=message_id,
                conversation_id=conversation, timestamp=1,
            ))
        else:
            body = {"message_id": message_id, "scope": "thread", "expected_turn_id": claim.request_id}
        return post("/client/turn-stop", conversation, body)

    with ExitStack() as life:
        server.start()
        life.callback(server.stop)
        turns = [_running_turn(agent, paths, post, channel, user, i) for i in range(30)]
        selected = turns[:10]
        leases = life.enter_context(ExitStack())
        for _, owner, claim in selected[::2]:
            manager = owner.subagents
            child = manager.create_run(goal="等待主回合", parent_id=claim.request_id,
                                       root_id=claim.request_id, depth=1, role="worker")
            attempt = manager.lifecycle.prepare_runner_attempt(child.id).runner_active_attempt_id
            leases.enter_context(runner_session_lease(RunnerSessionPoolLease(manager, child.id, attempt_id=attempt)))

        context = GatewayRunContext(agent, paths, tmp_path / "config.yaml")
        context.stop_lane_binding.set_result(server.server._lanes)
        dispatcher = _RequestDispatcher(context, paths)
        life.callback(dispatcher.shutdown)
        lanes = dispatcher.maintenance_lanes
        registered = threading.Event()
        register = stop_convergence.register_stop_obligation_waker

        def ready(*args, **kwargs):
            release = register(*args, **kwargs)
            registered.set()
            return release

        monkeypatch.setattr(stop_convergence, "register_stop_obligation_waker", ready)
        # 子代理租约始终由测试握住。即使机器繁忙，判据也只是 HTTP 栈有没有做过收尾。
        request = threading.local()
        finish = server.server._finish_http_request
        calls = []

        def serve(*args):
            request.active = True
            try:
                return finish(*args)
            finally:
                request.active = False

        def observe(module, name):
            original = vars(module)[name]

            def counted(*args, **kwargs):
                if vars(request).get("active"):
                    calls.append(name)
                return original(*args, **kwargs)

            monkeypatch.setattr(module, name, counted)

        monkeypatch.setattr(server.server, "_finish_http_request", serve)
        observe(SubAgentManager, "creation_guard")
        observe(stop_convergence, "_freeze_descendant_runners")
        observe(stop_convergence, "evaluate_stop_proofs")
        observe(operations, "execute_gateway_conversation_control")
        delivered = {claim.request_id: threading.Event() for _, _, claim in selected}
        completed = {key: threading.Event() for key in delivered}
        write = operations._stop_receipt_write

        def written(paths, receipt):
            write(paths, receipt)
            acted = receipt.stop_manifest["acted"]
            if acted:
                for key in acted["requests"]:
                    delivered[key].set()
                    if receipt.state == "completed":
                        completed[key].set()

        monkeypatch.setattr(operations, "_stop_receipt_write", written)
        lanes.start()
        life.callback(lanes.stop, 10)
        assert registered.wait(10)
        with ThreadPoolExecutor(max_workers=len(selected)) as clients:
            replies = list(clients.map(stop, selected))
        assert not calls, calls
        assert len({r["operation_id"] for r in replies}) == len(selected)
        for reply, (_, _, claim) in zip(replies, selected, strict=True):
            assert reply["ok"] and reply["control_state"] == "prepared"
            assert reply["request_id"] == claim.request_id and reply["receipt_id"] == reply["operation_id"]
            assert reply["delivery_status"] == "unknown"
            assert "convergence" not in reply.get("details", {})
            assert "等待送达" in reply["message"] and "预计" in reply["message"] and "秒" in reply["message"]
            receipt = operations.read_gateway_control_operation(paths, reply["operation_id"])
            assert receipt.stop_manifest["stop_requests"] == [claim.request_id]
        assert all(event.wait(60) for event in delivered.values())
        assert not any(event.is_set() for event in completed.values())
        leases.close()
        for _, owner, claim in selected:
            _finish_turn(paths, owner, claim)
        for reply, (_, _, claim) in zip(replies, selected, strict=True):
            # 读库正忙时收尾会重做，程序自己的期限是 120 秒；只等 60 秒，机器忙时会误判。
            assert completed[claim.request_id].wait(stop_convergence.STOP_CONVERGENCE_DEADLINE_SECONDS)
            receipt = operations.read_gateway_control_operation(paths, reply["operation_id"])
            assert receipt.state == "completed"
            assert receipt.result["details"]["convergence"]["proofs"] == dict.fromkeys(
                stop_convergence.STOP_PROOF_NAMES, True)
            assert read_json_file(paths.terminal / claim.path.name)["terminal_response"]["status"] == "interrupted"
        assert all(not read_json_file(claim.path).get("cancel_requested") for _, _, claim in turns[10:])

        # 网关仍开放，不能靠关闭整个 HTTP 服务使停止线程消失。
        prefixes = ("gateway-http-stop", "stop-cleanup", "cancel-")
        for thread in threading.enumerate():
            if thread.name.startswith(prefixes):
                thread.join(2)
        assert not [t.name for t in threading.enumerate() if t.name.startswith(prefixes)]


def test_original_runner_exits_after_its_own_cancelled_projection(tmp_path):
    """栅栏使 worker 先写取消终态，控制方还没写 stop_receipt 时也要留住原会话退出。"""
    manager = SimpleAgent(AgentConfig(
        my_agent_home=str(tmp_path / "home"), model_backend="echo",
    ), tmp_path).subagents
    child = manager.create_run(goal="等待原轮退出")
    active = manager.lifecycle.prepare_runner_attempt(child.id)
    attempt = active.runner_active_attempt_id
    assert active.attributes["runtime_authority"]["attempt_id"] == attempt
    with runner_session_lease(RunnerSessionPoolLease(manager, child.id, attempt_id=attempt)) as session:
        def cancel(task):
            task.status = "CANCELLED"
            task.failure_type = "cancelled"
            task.runner_active_attempt_id = ""
            task.ended_at = session["started_at"]

        cancelled = manager.mutate(child.id, cancel)
        assert "cancel_subagents" not in cancelled.attributes
        exit_fact = {**session, "status": "completed", "ended_at": session["started_at"]}
        for key in ("attempt_id", "session_id", "worker_birth_token", "process_epoch"):
            assert not manager.save_runner_session(child.id, {**exit_fact, key: uuid4().hex}, now=exit_fact["ended_at"])
        assert manager.load(child.id).attributes["runner_session"]["status"] == "running"
    closed = manager.load(child.id)
    assert closed.status == "CANCELLED"
    observed = closed.attributes["runner_session"]
    assert observed["status"] == "completed" and observed["ended_at"] >= session["started_at"]
    assert not manager.save_runner_session(child.id, {**session, "status": "running"}, now=observed["ended_at"])


def test_runner_grace_is_shared_across_the_batch(monkeypatch):
    """第三次观测代表协作退出。第一名退出之前，全批应已进入协作期。"""
    probes = Counter()
    all_seen_on_exit = []

    def observe(runner):
        probes[runner.run_id] += 1
        exited = probes[runner.run_id] == 3
        if exited:
            all_seen_on_exit.append(len(probes))
        return {**runner.report, "identity_confirmed": True, "host_exited": exited}

    monkeypatch.setattr(cancellation, "cleanup_runner_stop", observe)
    monkeypatch.setattr(cancellation_hosts, "cleanup_runner_stop", observe)
    monkeypatch.setattr(cancellation_hosts, "os", SimpleNamespace(kill=lambda *_: pytest.fail("协作退出不应发信号")))
    stops = tuple(cancellation.FrozenSubagentStop(
        {"run_id": str(i), "thread_interrupt": "attempt_signaled"},
        cancellation_hosts.FrozenRunnerStop(
            {"status": "cooperative_requested"}, pid=i + 1, birth_token=uuid4().hex, run_id=str(i),
        ),
    ) for i in range(30))
    result = cancellation.cleanup_subagent_stops(cancellation.FrozenSubagentStops(stops))
    assert result["ok"] and len(result["cancelled"]) == len(stops)
    assert all_seen_on_exit == [len(stops)] * len(stops)
