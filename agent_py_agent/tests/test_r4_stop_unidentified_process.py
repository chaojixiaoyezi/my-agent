"""原受管进程凭据缺失或单次读盘故障时，同批健康进程仍独立收到停止。"""

import errno
import time
from contextlib import ExitStack
from subprocess import TimeoutExpired

import pytest

from agent_py_agent.agent.gateway_parts import control_operation_service as operations
from agent_py_agent.agent.gateway_parts import stop_convergence
from agent_py_agent.agent.gateway_parts.io import read_json_file
from agent_py_agent.agent.tooling.process_session_store import ProcessSessionTransaction
from agent_py_agent.tests.test_r4_stop_overdue_frozen_targets import _failed_stop, _live_process
from agent_py_agent.tests.test_stop_convergence_state_machine import _obligations, _thread
from agent_py_agent.tests.test_stop_convergence_state_machine import gateway as gateway


@pytest.mark.parametrize("fault", ["identity_missing", "transient_eio"])
def test_frozen_process_missing_authority_does_not_mask_its_sibling(gateway, monkeypatch, tmp_path, fault):
    agent, paths, _ = gateway
    thread_id = _thread(gateway).thread_id
    agent.conversation_store.tasks.bind(
        {"thread_id": thread_id, "task_id": "finished-task", "goal": "已结束的后台轮", "status": "cancelled"}
    )
    with ExitStack() as live:
        suspect, original, store = live.enter_context(_live_process(agent, thread_id, tmp_path / "first"))
        sibling, healthy, _ = live.enter_context(_live_process(agent, thread_id, tmp_path / "second"))
        for session_id, host in ((suspect, original), (sibling, healthy)):
            record = store.load(session_id).record
            assert record["status"] == "running" and record["pid"] == host.pid
            assert record["child_pid"] > 0 and record["child_pid_birth_token"]
        path = _failed_stop(gateway, monkeypatch)
        frozen = read_json_file(path)["stop_manifest"]
        assert set(frozen["candidates"]["processes"]) == set(frozen["stop_processes"]) == {suspect, sibling}
        delivered = []
        request_stop = ProcessSessionTransaction.request_stop_with_coverage

        def observe_delivery(transaction, *args, **kwargs):
            selection = request_stop(transaction, *args, **kwargs)
            delivered.extend(record["session_id"] for record in selection.receipt.records)
            return selection

        monkeypatch.setattr(ProcessSessionTransaction, "request_stop_with_coverage", observe_delivery)
        load = ProcessSessionTransaction.load

        def observe_original(transaction, session_id):
            if session_id != suspect:
                return load(transaction, session_id)
            if fault == "transient_eio":
                raise OSError(errno.EIO, "original process ledger read")
            # 原 host 会在账本消失时保护性回收 child；仅对 Gateway 的这次读呈现缺件。
            return None

        with monkeypatch.context() as outage:
            outage.setattr(ProcessSessionTransaction, "load", observe_original)
            unavailable = store.load(suspect)
            assert not unavailable.record
            if fault == "identity_missing":
                assert not unavailable.load_error
            else:
                assert unavailable.load_error["error_type"] == "OSError"

            operations.drain_stop_obligations(agent, paths)
            healthy.wait(10)
            assert store.load(sibling).record["stop_requested"]
            assert original.poll() is None and delivered == [sibling]
            receipt = read_json_file(path)
            manifest = receipt["stop_manifest"]
            detail = receipt["result"]["details"]["convergence"]
            assert receipt["state"] == "physical_exit_unconfirmed"
            assert manifest["acted"]["processes"] == [sibling]
            assert not detail["proofs"]["physical_exit"]
            assert any(row["kind"] == "process" and row["id"] == suspect
                       and set(row["missing"]) == set(stop_convergence.STOP_PROOF_NAMES) for row in detail["pending"])
            if fault == "identity_missing":
                assert manifest["complete"] is False
                assert manifest["fence_errors"]["process_delivery"] == "original_identity_unavailable"
                assert not manifest.get("pending_first_delivery") and not _obligations(gateway)
            else:
                assert manifest.get("fence_errors", {}).get("process_delivery") != "original_identity_unavailable"
                assert manifest["pending_first_delivery"] and _obligations(gateway) == [path.stem]
        assert not store.load(suspect).record["stop_requested"]
        if fault == "identity_missing":
            operations.drain_stop_obligations(agent, paths)
            assert delivered == [sibling] and original.poll() is None
            return

        deadline = time.monotonic() + 10
        while True:
            delay = operations.drain_stop_obligations(agent, paths)
            receipt = read_json_file(path)
            record = store.load(suspect).record
            remaining = deadline - time.monotonic()
            diagnosis = (receipt["state"], receipt["stop_manifest"]["acted"], receipt["result"]["details"]["convergence"],
                         record["status"], record["stop_requested"], delay, _obligations(gateway))
            if record["stop_requested"] and suspect in receipt["stop_manifest"]["acted"]["processes"]:
                break
            assert remaining > 0 and delay is not None, diagnosis
            time.sleep(min(delay, remaining))
        try:
            original.wait(max(0, remaining))
        except TimeoutExpired:
            pytest.fail(f"原进程在期限内未退出：{diagnosis}")
        assert delivered == [sibling, suspect]
        assert set(receipt["stop_manifest"]["acted"]["processes"]) == {suspect, sibling}
