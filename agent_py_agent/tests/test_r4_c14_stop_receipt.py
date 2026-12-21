"""同一停止操作先交车道、再确认送达，最后用原执行代次核准退出。"""
from contextlib import ExitStack
from threading import Event, current_thread

import pytest

from agent_py_agent.agent.concurrency.interrupt import (
    InterruptHandle,
    close_continuation_interrupt,
    register_interruptible,
)
from agent_py_agent.agent.conversation.control_commands import conversation_request_interrupt_name
from agent_py_agent.agent.gateway_parts import control_operation_service as operations
from agent_py_agent.agent.gateway_parts import request_worker, stop_convergence
from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file_atomic
from agent_py_agent.tests.test_r4_stop_prepared_recovery import _bound_request
from agent_py_agent.tests.test_stop_convergence_state_machine import (
    _ALL_PROVEN,
    _queued,
    _receipt_path,
    _request,
    _thread,
)
from agent_py_agent.tests.test_stop_convergence_state_machine import gateway as gateway


def test_stop_handoff_receipt_follows_original_cancel_and_exit_evidence(gateway):
    agent, paths, server = gateway
    claim, repo, run = _bound_request(gateway, _thread(gateway))
    target = claim.request_id
    body = {"command": "/stop", "metadata": {"message_id": "proof-before-ack"}}
    note = Event()

    def post():
        return _request(gateway, "POST", "/control", body)

    def assert_unknown(reply, state="prepared"):
        assert reply["delivery_status"] == "unknown" and reply["control_state"] == state, reply
        if state == "prepared":
            # 708 起锁被占时首回执停在 prepared，尚无任何收敛证明。
            assert "convergence" not in reply.get("details", {}), reply
            assert "已送达" not in reply["message"] and "等待送达" in reply["message"]
        else:
            assert reply["details"]["convergence"]["proofs"] == dict.fromkeys(_ALL_PROVEN, False)
            assert "已送达" not in reply["message"]

    def prove_on_stop_lane():
        assert current_thread().name.startswith("gateway-http-stop")
        # 有调度器时第一段发布原代围栏，返回 0 表示投递和核证已就绪。
        assert operations.drain_stop_obligations(agent, paths) == 0
        return operations.drain_stop_obligations(agent, paths)

    generation = {target: [claim.execution_attempt_id, claim.lease_epoch, run["agent_run_id"], run["attempt_id"]]}
    with ExitStack() as life:
        life.callback(stop_convergence.register_stop_obligation_waker(paths, note.set))
        handle = InterruptHandle()
        life.callback(close_continuation_interrupt, handle)
        life.enter_context(register_interruptible(conversation_request_interrupt_name(target), handle=handle))
        code, pending = post()
        assert code == 202 and note.is_set(), pending
        assert_unknown(pending)
        op = pending["operation_id"]
        path = _receipt_path(gateway, op)
        stored = read_json_file(path)
        assert stored["stop_manifest"]["stop_request_generations"] == generation
        assert stored["state"] == "prepared" and stored["stop_manifest"]["acted"] is None
        old = path.read_bytes()
        code, reread = _request(gateway, "GET", f"/control-status/{op}")
        assert code == 200 and reread["operation_id"] == op and path.read_bytes() == old
        assert_unknown(reread)
        code, replay = post()
        assert code == 202 and replay["operation_id"] == op and path.read_bytes() == old
        assert_unknown(replay)

        future = server.server._lanes.submit_stop_maintenance(prove_on_stop_lane)
        assert future is not None
        future.result(10)
        code, delivered = _request(gateway, "GET", f"/control-status/{op}")
        assert code == 200 and delivered["operation_id"] == op and delivered["control_state"] == "stop_convergence_pending"
        evidence = delivered["details"]["convergence"]["proofs"]
        assert delivered["delivery_status"] == "accepted" and evidence["cancel_delivered"] is True, delivered
        assert evidence["physical_exit"] is False and "已送达" in delivered["message"]
        assert claim.path.is_file() and read_json_file(claim.path)["cancel_requested"] is True
        assert repo.get_attempt(run["attempt_id"])["status"] == "cancelled"

        positive = read_json_file(path)
        # 等磁盘真的进入 pending 才模拟旧版回执，使用首个 HTTP 回执中尚未确认的四证。
        stored = read_json_file(path)
        assert stored["state"] == "stop_convergence_pending"
        stored["result"]["details"]["convergence"]["proofs"] = dict.fromkeys(_ALL_PROVEN, False)
        stored["result"].pop("delivery_status", None)
        stored["result"]["message"] = "停止已送达，正在确认目标全部退出；可用同一 operation_id 查询进度。"
        write_json_file_atomic(path, stored)
        old = path.read_bytes()
        code, reread = _request(gateway, "GET", f"/control-status/{op}")
        assert code == 200 and reread["operation_id"] == op and path.read_bytes() == old
        assert_unknown(reread, "stop_convergence_pending")
        write_json_file_atomic(path, positive)

        # 旧回执也可能保留真实资源失败；已核实的取消与该失败分开，显式拒绝仍须保留。
        legacy = read_json_file(path)
        original_error = "原资源仍未退出，请核实原任务。"
        legacy["result"].update(ok=False, delivery_status="unknown", error_code="TASK_RESOURCE_STOP_UNCONFIRMED")
        legacy["result"]["details"]["stop_message"] = original_error
        for previous, expected in (("unknown", "accepted"), ("rejected", "rejected")):
            legacy["result"]["delivery_status"] = previous
            write_json_file_atomic(path, legacy)
            old = path.read_bytes()
            code, observed = _request(gateway, "GET", f"/control-status/{op}")
            assert code == 200 and observed["operation_id"] == op and path.read_bytes() == old
            assert observed["delivery_status"] == expected and observed["ok"] is False
            assert observed["error_code"] == "TASK_RESOURCE_STOP_UNCONFIRMED"
            assert observed["details"]["stop_message"] == original_error
            assert observed["details"]["convergence"]["proofs"] == evidence
        write_json_file_atomic(path, positive)

        request_worker._finish_claimed_gateway_request(
            paths, claim.path, target, {"id": target, "status": "interrupted", "ok": False, "response": "已中断"},
            conversation_store=agent.conversation_store, execution_agent=agent,
            expected_execution_attempt_id=claim.execution_attempt_id, expected_lease_epoch=claim.lease_epoch,
        )
    assert (paths.terminal / f"{target}.json").is_file() and not claim.path.exists()
    code, finished = post()
    assert code == 200 and finished["control_state"] == "completed" and finished["operation_id"] == op, finished
    assert finished["details"]["convergence"]["proofs"] == _ALL_PROVEN and finished["delivery_status"] == "accepted"
    assert read_json_file(path)["stop_manifest"]["stop_request_generations"] == generation


@pytest.mark.parametrize("window", ["concurrent_post", "busy_after_write"])
def test_first_stop_write_preserves_handoff_on_readback(gateway, monkeypatch, window):
    agent, paths, _ = gateway
    original = _queued(gateway, _thread(gateway), "queued")
    write = operations._stop_receipt_write
    replies = []

    def post():
        return _request(gateway, "POST", "/client/turn-stop", {"message_id": "first-write"})

    def publish(paths, receipt):
        if window == "concurrent_post":
            # 原请求持有操作锁，另一条同号请求先写入原代清单。
            replies.append(post())
        write(paths, receipt)
        if window == "busy_after_write":
            raise BlockingIOError("首写已完成，后续步骤暂忙")

    with ExitStack() as life, monkeypatch.context() as fault:
        life.callback(stop_convergence.register_stop_obligation_waker(paths, Event().set))
        fault.setattr(operations, "_stop_receipt_write", publish)
        replies.append(post())
        assert len(replies) == (2 if window == "concurrent_post" else 1)
        op = replies[0][1]["operation_id"]
        for code, reply in replies:
            assert code == 202 and reply["operation_id"] == op, reply
            assert reply["control_state"] == "prepared" and reply["delivery_status"] == "unknown", reply
            assert "convergence" not in reply.get("details", {}), reply
        assert read_json_file(_receipt_path(gateway, op))["state"] == "prepared"
    assert operations.drain_stop_obligations(agent, paths) is None
    assert read_json_file(paths.terminal / original.name)["terminal_response"]["status"] == "cancelled"


def _assert_incomplete(reply, op, delivery):
    facts = reply["details"]["convergence"]
    assert reply["operation_id"] == op and facts["manifest_complete"] is False
    assert reply["delivery_status"] == delivery and facts["proofs"] == dict.fromkeys(_ALL_PROVEN, False), reply
    assert "停止已送达" not in reply["message"]


def _cold_read_incomplete(workspace, path, missing_task):
    from pathlib import Path

    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.gateway_parts.http_service import (
        GatewayHTTPServer,
        GatewayHTTPServerParams,
    )
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths
    from agent_py_agent.agent.settings import AgentConfig

    agent = SimpleAgent(AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False), Path(workspace))
    paths = gateway_paths(agent)
    path = Path(path)
    op = path.stem
    assert operations.gateway_control_operation_path(paths, op) == path
    server = GatewayHTTPServer(0, paths, params=GatewayHTTPServerParams(agent=agent))
    server.start()
    try:
        for stored_delivery, expected in (("accepted", "unknown"), ("rejected", "rejected")):
            legacy = read_json_file(path)
            if stored_delivery == "rejected":
                legacy["result"]["delivery_status"] = stored_delivery
                write_json_file_atomic(path, legacy)
            assert legacy["result"]["delivery_status"] == stored_delivery
            facts = legacy["result"]["details"]["convergence"]
            before = path.read_bytes()
            for _ in range(2):
                code, public = _request((agent, paths, server), "GET", f"/control-status/{op}")
                assert code == 200 and public["control_state"] == legacy["state"]
                _assert_incomplete(public, op, expected)
                assert public["details"]["convergence"]["pending"] == facts["pending"]
                assert public.get("error_code") == legacy["result"].get("error_code")
                assert path.read_bytes() == before
                assert agent.conversation_store.tasks.load(missing_task).status == "active"
    finally:
        server.stop()


@pytest.mark.parametrize("processing", [False, True], ids=["queued", "processing"])
def test_one_corrupt_task_read_leaves_original_stop_scope_unverified(gateway, monkeypatch, tmp_path, processing):
    import subprocess
    import sys

    from agent_py_agent.agent.gateway_parts.queue_service import claim_request
    from agent_py_agent.tests.test_stop_convergence_state_machine import _queued, _settled

    agent, paths, _ = gateway
    tasks = agent.conversation_store.tasks
    thread = _thread(gateway)
    hidden = "omitted-original"
    tasks.bind({"thread_id": thread.thread_id, "task_id": hidden, "goal": "仍应核实", "status": "active"})
    source = tasks.storage.task_path(hidden)
    original = source.read_bytes()
    queued = _queued(gateway, thread, "visible-request")
    claim = claim_request(paths, queued) if processing else None
    if processing:
        assert claim is not None
    active_report = tasks.active_report
    native_errors = []

    def broken_read_once(thread_id):
        if native_errors or thread_id != thread.thread_id:
            return active_report(thread_id)
        try:
            source.write_bytes(b'{"task_id":')
            links, errors = active_report(thread_id)
            native_errors.extend(errors)
            return links, errors
        finally:
            source.write_bytes(original)

    message = {"command": "/stop", "metadata": {"message_id": "incomplete-source"}}
    with monkeypatch.context() as patch:
        patch.setattr(tasks, "active_report", broken_read_once)
        code, first = _request(gateway, "POST", "/control", message)
    assert code in (200, 202)
    assert [(row["task_id"], row["error_type"]) for row in native_errors] == [(hidden, "JSONDecodeError")]
    op = first["operation_id"]
    path = _receipt_path(gateway, op)
    saved = read_json_file(path)
    manifest = saved["stop_manifest"]
    assert manifest["complete"] is False and manifest["candidates"]["roots"] == []
    assert manifest["acted"]["requests"] == [queued.stem]
    assert tasks.load(hidden).status == "active" and source.read_bytes() == original
    state = "stop_convergence_pending" if processing else "physical_exit_unconfirmed"
    assert first["control_state"] == state, first
    if processing:
        assert read_json_file(claim.path)["cancel_requested"] is True
    else:
        assert _settled(gateway, queued)
    _assert_incomplete(first, op, "unknown")
    assert saved["result"]["details"]["convergence"]["proofs"] == dict.fromkeys(_ALL_PROVEN, False)

    # 全新解释器从相同的旧回执读起，明确拒绝与未知各做两次 GET，再让原进程重放同一操作。
    later = _queued(gateway, thread, "arrived-after-freeze")
    saved["result"]["delivery_status"] = "accepted"
    saved["result"]["message"] = "停止已送达，正在确认目标全部退出。"
    legacy_proofs = saved["result"]["details"]["convergence"]["proofs"]
    if processing:
        legacy_proofs["cancel_delivered"] = True
    else:
        legacy_proofs.update(_ALL_PROVEN)
    write_json_file_atomic(path, saved)
    script = ("import runpy,sys; ns=runpy.run_path(sys.argv[1]); "
              "ns['_cold_read_incomplete'](*sys.argv[2:])")
    subprocess.run([sys.executable, "-c", script, __file__, str(tmp_path), str(path), hidden], check=True, timeout=45)
    write_json_file_atomic(path, saved)
    before_replay = path.read_bytes()
    code, replay = _request(gateway, "POST", "/control", message)
    assert code in (200, 202) and replay["control_state"] == state
    _assert_incomplete(replay, op, "unknown")
    assert path.read_bytes() == before_replay
    assert read_json_file(path)["stop_manifest"]["candidates"] == manifest["candidates"]
    assert tasks.load(hidden).status == "active" and source.read_bytes() == original
    assert later.is_file() and not read_json_file(later).get("cancel_requested")


def test_redriven_stop_without_new_outcome_names_the_frozen_running_target():
    """CI5：重驱发现冻结目标已停、本拍没有新执行结果时，completed 结论仍标原在跑回合（普通 /stop 没有 expected_turn_id）。"""
    from types import SimpleNamespace

    manifest = {"stop_requests": ["turn-live", "turn-queued", "turn-other"], "stop_request_generations": {
        "turn-live": ["gateway-attempt-1", 1, "run-1", "attempt-1"], "turn-queued": ["", 0, "", ""],
        "turn-other": ["gateway-attempt-2", 1, "", ""]}}
    acted = {"requests": ["turn-live"], "roots": [], "turns": [], "processes": []}
    plain = SimpleNamespace(expected_turn_id="")
    result = operations._redriven_stop_result(plain, None, acted, manifest)
    assert (result["ok"], result["request_id"], result["delivery_status"]) == (True, "turn-live", "accepted"), result
    assert result["details"] == {"redriven": False}
    # 排队项不是在跑回合；多于一个在跑目标时不指认其一；客户端钉住的回合始终优先。
    assert operations._redriven_stop_result(plain, None, {**acted, "requests": ["turn-queued"]}, manifest)["request_id"] == ""
    both = {**acted, "requests": ["turn-live", "turn-other"]}
    assert operations._redriven_stop_result(plain, None, both, manifest)["request_id"] == ""
    pinned = SimpleNamespace(expected_turn_id="turn-pinned")
    assert operations._redriven_stop_result(pinned, None, acted, manifest)["request_id"] == "turn-pinned"
    # 首次领取晚于冻结的排队原件已有执行身份，同样是被停下的在跑回合。
    late = {**manifest, "activated_first_claims": {"turn-queued": ["", "gateway-attempt-3", 0, "run-3", "attempt-3", 0.0]}}
    queued = {**acted, "requests": ["turn-queued"]}
    assert operations._redriven_stop_result(plain, None, queued, late)["request_id"] == "turn-queued"

