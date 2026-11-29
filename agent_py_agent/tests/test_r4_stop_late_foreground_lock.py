from concurrent.futures import ThreadPoolExecutor
from threading import Event

from agent_py_agent.agent.gateway_parts import execution_target, stop_convergence
from agent_py_agent.agent.gateway_parts.io import locked_file_transition, read_json_file
from agent_py_agent.agent.gateway_parts.queue_service import claim_request
from agent_py_agent.agent.gateway_parts.request_binding import GatewayTaskBindingWriter
from agent_py_agent.tests.test_r4_c14_stop_queue_freeze import _ask
from agent_py_agent.tests.test_stop_convergence_state_machine import (
    _ALL_PROVEN,
    _receipt_path,
    _request,
    _settled,
    _thread,
)
from agent_py_agent.tests.test_stop_convergence_state_machine import gateway as gateway


def test_original_stop_does_not_wait_on_new_foreground_claim_json(gateway, monkeypatch):
    agent, paths, _ = gateway
    thread = _thread(gateway)
    old = _ask(gateway, "queued-before-inventory")
    freeze = stop_convergence._stop_fence_roots
    ready, resume = Event(), Event()
    attempted = Event()
    new_path = None
    native_read = execution_target.read_json_file_report

    def pause(*args):
        manifest = args[4]
        assert manifest["candidates"]["requests"] == [old.stem]
        assert thread.thread_id in manifest["thread_ids"]
        ready.set()
        assert resume.wait(8)
        return freeze(*args)

    def watch(path, **kwargs):
        if path == new_path and resume.is_set():
            attempted.set()
        return native_read(path, **kwargs)

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as worker:
        patch.setattr(stop_convergence, "_stop_fence_roots", pause)
        patch.setattr(execution_target, "read_json_file_report", watch)
        stop = worker.submit(_request, gateway, "POST", "/client/turn-stop",
                             {"scope": "thread", "thread_id": thread.thread_id, "message_id": "stop-before-late-claim"})
        try:
            assert ready.wait(6), stop.result(0) if stop.done() else "未进入权威冻结"
            later = _ask(gateway, "late-claim-in-same-thread")
            session = claim_request(paths, later)
            assert session is not None
            new_path = session.path
            assert GatewayTaskBindingWriter(new_path, later.stem, execution_attempt_id=session.execution_attempt_id).bind_conversation_claim(thread.thread_id)
            claim = agent.conversation_store.claims.acquire({
                "thread_id": thread.thread_id, "task_id": f"gateway:{later.stem}", "reason": "gateway_foreground_turn",
            })
            assert claim["claim_id"]
            target = execution_target.read_gateway_execution_target(paths, agent.conversation_store, thread.thread_id)
            assert target is not None and target.turn_id == later.stem and target.claim_id == claim["claim_id"]
            before = new_path.read_bytes()
            with locked_file_transition(new_path):
                resume.set()
                try:
                    status, response = stop.result(timeout=2)
                except TimeoutError:
                    assert attempted.is_set(), "超时期间未观察到读取后来前台请求"
                    raise AssertionError("原停止等待未在冻结清单中的前台请求 JSON 写锁") from None
                assert not attempted.is_set()
                assert status == 200 and response["control_state"] == "completed", response
                assert response["details"]["convergence"]["proofs"] == _ALL_PROVEN
                assert _settled(gateway, old)
            assert new_path.read_bytes() == before
            assert agent.conversation_store.claims.load(thread.thread_id)["claim_id"] == claim["claim_id"]
            manifest = read_json_file(_receipt_path(gateway, response["operation_id"]))["stop_manifest"]
            assert manifest["complete"] and manifest["candidates"]["requests"] == manifest["acted"]["requests"] == [old.stem]
        finally:
            resume.set()
