"""停止已封住原代、写 executing 遇到一次 EIO 后，由磁盘上的原义务继续送达。"""
import errno
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.concurrency.interrupt import (
    register_interrupt_wakeup,
    register_interruptible,
)
from agent_py_agent.agent.conversation.control_commands import conversation_request_interrupt_name
from agent_py_agent.agent.gateway_parts import control_operation_service as operations
from agent_py_agent.agent.gateway_parts import request_worker, stop_convergence
from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file_atomic
from agent_py_agent.agent.gateway_parts.queue_service import claim_request
from agent_py_agent.agent.gateway_parts.request_binding import GatewayTaskBindingWriter
from agent_py_agent.agent.runtime_db.operations import RuntimeStopFenced
from agent_py_agent.tests.kept_helpers import drop_kept, kept_bytes, kept_mtime_ns, put_kept
from agent_py_agent.tests.test_r3_stop_runner_proofs import (
    _hold_pending_write,
    _track_inventory_reads,
)
from agent_py_agent.tests.test_stop_convergence_state_machine import (
    _ALL_PROVEN,
    _obligations,
    _queued,
    _receipt_path,
    _request,
    _stop,
    _thread,
)
from agent_py_agent.tests.test_stop_convergence_state_machine import gateway as gateway


def _bind_run(agent, claim, thread):
    repo = agent.subagents.runtime_db
    run = repo.record_run_creation(owner_id=agent.home_paths.owner_id, conversation_task_id="task",
                                   run_id="main", thread_id=thread.thread_id, role="main")
    binding = GatewayTaskBindingWriter(claim.path, claim.request_id, execution_attempt_id=claim.execution_attempt_id)
    assert binding.bind_runtime_authority({"invocation_run_id": claim.request_id, "task_id": "task", "run_id": "main",
                                         "agent_run_id": run["agent_run_id"], "attempt_id": run["attempt_id"]})
    return repo, run


def _bound_request(gateway, thread):
    claim = claim_request(gateway[1], _queued(gateway, thread, "message"))
    assert claim is not None
    repo, run = _bind_run(gateway[0], claim, thread)
    return claim, repo, run


@pytest.mark.parametrize(("window", "discovery"), [
    ("after_prepared", "legacy_without_file_fence"), ("after_request_fence", "cold"),
    ("before_executing", "cold"), ("before_executing", "get"), ("before_executing", "retention"),
    ("after_executing", "cold"), ("before_executing", "expired"), ("after_cancel", "expired"),
    ("before_executing", "expired_missing"),
])
def test_prepared_stop_recovers_its_original_attempt_after_single_write_failure(gateway, monkeypatch, window, discovery):
    agent, paths, _ = gateway
    thread = _thread(gateway)
    claim, repo, run = _bound_request(gateway, thread)
    already_delivered = window == "after_cancel"
    expired = discovery in {"expired", "expired_missing"}
    original_write = operations._stop_receipt_write
    original_fence = stop_convergence._fence_request_bindings
    failed = []

    def db_fence():
        with closing(sqlite3.connect(repo.db_path)) as connection:
            return connection.execute("SELECT stop_id FROM thread_stop_fences WHERE attempt_id=?",
                                      (run["attempt_id"],)).fetchone()

    def fail_after_request(paths, scope, manifest, operation_id):
        original_fence(paths, scope, manifest, operation_id)
        assert db_fence() is None
        assert read_json_file(claim.path)["tool_stop_fence"] == operation_id
        failed.append(operation_id)
        raise OSError(errno.EIO, "interrupted after request fence publication")

    def fail_at_write(paths, receipt):
        if window == "after_prepared" and receipt.state == "prepared" and receipt.stop_manifest:
            original_write(paths, receipt)
            assert not read_json_file(claim.path).get("tool_stop_fence")
            assert db_fence() is None
            failed.append(receipt.operation_id)
            raise OSError(errno.EIO, "interrupted before either fence")
        interrupted_state = "stop_convergence_pending" if already_delivered else "executing"
        if receipt.state != interrupted_state or failed:
            return original_write(paths, receipt)
        assert db_fence() == (receipt.operation_id,)
        assert read_json_file(claim.path)["tool_stop_fence"] == receipt.operation_id
        if window == "after_executing":
            original_write(paths, receipt)
        failed.append(receipt.operation_id)
        raise OSError(errno.EIO, "interrupted executing receipt publication")

    ready, cancelled, exit_allowed = Event(), Event(), Event()

    def executing():
        with register_interruptible(conversation_request_interrupt_name(claim.request_id)), register_interrupt_wakeup(cancelled):
            ready.set()
            assert exit_allowed.wait(30)

    with ThreadPoolExecutor(1) as workers:
        future = workers.submit(executing)
        try:
            assert ready.wait(5)
            with monkeypatch.context() as patch:
                if window == "after_request_fence":
                    patch.setattr(stop_convergence, "_fence_request_bindings", fail_after_request)
                else:
                    patch.setattr(operations, "_stop_receipt_write", fail_at_write)
                assert _stop(gateway, "stop-single-eio")[0] == 500
            operation_id, = failed
            receipt_path = _receipt_path(gateway, operation_id)
            receipt = read_json_file(receipt_path)
            expected_state = "executing" if window in {"after_executing", "after_cancel"} else "prepared"
            assert receipt["state"] == expected_state and receipt["stop_manifest"]["stop_requests"] == [claim.request_id]
            if window == "before_executing" and discovery == "cold":
                stored = operations.read_gateway_control_operation(paths, operation_id)
                assert stored.stop_manifest["acted"] is None
                unproven = stop_convergence.evaluate_stop_proofs(
                    agent, paths, operations._receipt_scope(stored), stored.stop_manifest)
                assert not unproven["converged"] and unproven["proofs"] == dict.fromkeys(_ALL_PROVEN, False)
                missing = next(row for row in unproven["pending"] if (row["kind"], row["id"]) == ("request", claim.request_id))
                assert set(missing["missing"]) == set(_ALL_PROVEN)
            assert db_fence() == (None if window in {"after_request_fence", "after_prepared"} else (operation_id,))
            assert _obligations(gateway) == ([] if window == "after_prepared" else [operation_id])
            assert cancelled.is_set() == already_delivered and bool(read_json_file(claim.path).get("cancel_requested")) == already_delivered
            later = _queued(gateway, thread, "later")
            later_bytes = kept_bytes(later)
            sidecar = paths.root / "stop_obligations" / (operation_id + ".json")
            monkeypatch.setattr(stop_convergence, "_INDEXES", {})
            if discovery in {"get", "retention", "legacy_without_file_fence"}:
                sidecar.unlink(missing_ok=True)
                if discovery == "legacy_without_file_fence":
                    current = read_json_file(claim.path)
                    assert current["lease_started_at"] <= receipt["updated_at"]
                    assert current["runtime_authority"]["gateway_execution_attempt_id"] == claim.execution_attempt_id
                    assert [thread.thread_id, run["agent_run_id"], run["attempt_id"]] in receipt["stop_manifest"]["stop_attempts"]
                # 历史的 prepared 草案未写开始时间，首次取消期限仍从原回执计算。
                receipt["stop_manifest"].pop("stop_started_at", None)
                receipt["stop_manifest"].pop("stop_request_generations", None)
                write_json_file_atomic(receipt_path, receipt)
            before = kept_bytes(receipt_path)
            if discovery == "retention":
                summary = operations.prune_terminal_control_operations(paths, now=time.time(), retention_days=1, max_ms=1000)
                assert summary["kept_nonterminal"] == 1 and sidecar.exists()
            elif discovery == "cold":
                assert stop_convergence.due_stop_obligations(paths)[0] == [operation_id]
            code, projected = _request(gateway, "GET", f"/control-status/{operation_id}")
            assert code == 200 and projected["control_state"] == expected_state, projected
            assert kept_bytes(receipt_path) == before and sidecar.exists()
            if discovery in {"get", "retention", "legacy_without_file_fence"}:
                assert read_json_file(sidecar)["noted_at"] == receipt["updated_at"]
            assert cancelled.is_set() == already_delivered and bool(read_json_file(claim.path).get("cancel_requested")) == already_delivered

            if expired:
                monkeypatch.setattr(stop_convergence, "STOP_CONVERGENCE_DEADLINE_SECONDS", 0)
                code, projected = _request(gateway, "GET", f"/control-status/{operation_id}")
                assert code == 200 and projected["control_state"] == "physical_exit_unconfirmed"
                assert not all(projected["details"]["convergence"]["proofs"].values())
                assert kept_bytes(receipt_path) == before and cancelled.is_set() == already_delivered
            if discovery == "expired_missing":
                # 原执行仍在内存中；规范记录暂时缺失时无法核对 transport，更不能凭同名中断它。
                suspended_claim_bytes = kept_bytes(claim.path)
                drop_kept(claim.path)
                lane_time = time.time()
                monkeypatch.setattr(stop_convergence, "time", SimpleNamespace(time=lambda: lane_time, monotonic=time.monotonic))
                for _ in range(stop_convergence._STOP_OBLIGATION_FAILURE_LIMIT_COUNT + 1):
                    assert stop_convergence.due_stop_obligations(paths)[0] == [operation_id]
                    next_check = operations.drain_stop_obligations(agent, paths)
                    assert next_check is not None and 0 < next_check <= stop_convergence._STOP_CHECK_MAX_SECONDS
                    assert sidecar.is_file() and not cancelled.is_set()
                    lane_time += stop_convergence._STOP_CHECK_MAX_SECONDS
                uncertain = read_json_file(receipt_path)
                assert uncertain["state"] == "physical_exit_unconfirmed" and not cancelled.is_set()
                uncertainty = uncertain["result"]["details"]["convergence"]
                assert uncertainty["proofs"] == dict.fromkeys(_ALL_PROVEN, False)
                assert any(item["id"] == claim.request_id for item in uncertainty["pending"])
                assert uncertain["stop_manifest"]["pending_first_delivery"] is True
                before_retention = kept_bytes(receipt_path), sidecar.read_bytes()
                retention_now = max(uncertain["updated_at"], kept_mtime_ns(receipt_path) / 1e9) + 2 * 86400
                retained = operations.prune_terminal_control_operations(paths, now=retention_now, retention_days=1, max_ms=1000)
                assert retained["kept_referenced"] == 1 and retained["removed"] == 0
                assert (kept_bytes(receipt_path), sidecar.read_bytes()) == before_retention
                assert not cancelled.is_set() and kept_bytes(later) == later_bytes
                put_kept(claim.path, suspended_claim_bytes)
                # 保持同一进程的退避索引，无需重启、重新 POST 或 GET。
                assert stop_convergence.due_stop_obligations(paths)[0] == [operation_id]
            target_before = kept_bytes(claim.path)
            operations.drain_stop_obligations(agent, paths)
            driven = read_json_file(receipt_path)
            pending_state = "physical_exit_unconfirmed" if expired else "stop_convergence_pending"
            assert driven["state"] == pending_state and db_fence() == (operation_id,)
            assert not driven["result"]["details"]["convergence"]["proofs"]["physical_exit"]
            assert cancelled.is_set() and read_json_file(claim.path)["cancel_requested"]
            if already_delivered:
                assert kept_bytes(claim.path) == target_before
            assert driven["stop_manifest"]["candidates"] == receipt["stop_manifest"]["candidates"]
            assert driven["stop_manifest"]["acted"]["requests"] == [claim.request_id]
            assert read_json_file(claim.path)["execution_attempt_id"] == claim.execution_attempt_id
            assert kept_bytes(later) == later_bytes
            if expired:
                # 第二次处理时原代已收到取消，即使仍存活也不得重发首次取消。
                marked = kept_bytes(claim.path)
                code, repeated = _stop(gateway, "stop-single-eio")
                assert code == 202 and repeated["operation_id"] == operation_id
                assert repeated["control_state"] == "physical_exit_unconfirmed" and kept_bytes(claim.path) == marked
        finally:
            exit_allowed.set()
        future.result(5)

    request_worker._finish_claimed_gateway_request(paths, claim.path, claim.request_id,
        {"id": claim.request_id, "status": "interrupted", "ok": False, "response": "已中断"},
        conversation_store=agent.conversation_store, execution_agent=agent,
        expected_execution_attempt_id=claim.execution_attempt_id, expected_lease_epoch=claim.lease_epoch)
    monkeypatch.setattr(stop_convergence, "_INDEXES", {})
    operations.drain_stop_obligations(agent, paths)
    if expired:
        # 原有同编号核证入口在实际退出后复核四证。
        assert _stop(gateway, "stop-single-eio")[0] == 200
    code, completed = _request(gateway, "GET", f"/control-status/{operation_id}")
    assert code == 200 and completed["control_state"] == "completed", completed
    assert completed["details"]["convergence"]["proofs"] == _ALL_PROVEN
    assert not _obligations(gateway) and kept_bytes(later) == later_bytes


@pytest.mark.parametrize("manifest", [None, {"schema": "corrupt"}], ids=["plain_prepared", "bad_manifest"])
def test_unfrozen_or_corrupt_prepared_stop_cannot_authorize_recovery(gateway, monkeypatch, manifest):
    agent, paths, _ = gateway
    thread = _thread(gateway)
    code, stopped = _stop(gateway, "previous")
    assert code == 200
    operation_id = stopped["operation_id"]
    receipt_path = _receipt_path(gateway, operation_id)
    row = read_json_file(receipt_path)
    row.update(state="prepared", result={}, error={})
    row.pop("stop_manifest")
    if manifest is not None:
        row["stop_manifest"] = manifest
    write_json_file_atomic(receipt_path, row)
    monkeypatch.setattr(stop_convergence, "_INDEXES", {})
    later = _queued(gateway, thread, "untouched")
    before = kept_bytes(receipt_path), kept_bytes(later)

    code, projected = _request(gateway, "GET", f"/control-status/{operation_id}")
    if manifest is None:
        assert code == 200 and projected["control_state"] == "physical_exit_unconfirmed"
        assert projected["ok"] is False and projected["delivery_status"] == "unknown"
        assert projected["error_code"] == "STOP_PHYSICAL_EXIT_UNCONFIRMED"
        assert projected["details"]["convergence"]["manifest_complete"] is False
    else:
        assert code == 503 and projected["error_code"] == "CONTROL_OPERATION_RECEIPT_CORRUPT"
    operations.prune_terminal_control_operations(paths, now=time.time(), retention_days=1, max_ms=1000)
    assert _obligations(gateway) == []
    operations.drain_stop_obligations(agent, paths)
    assert (kept_bytes(receipt_path), kept_bytes(later)) == before


@pytest.mark.parametrize("legacy", [False, True], ids=["generation_witness", "legacy"])
@pytest.mark.parametrize("change", ["gateway_reclaim", "runtime_rebind"])
def test_prepared_stop_preserves_same_request_id_successor(gateway, monkeypatch, change, legacy):
    from agent_py_agent.agent.gateway_parts.recovery import (
        ProviderTransientResume,
        requeue_provider_transient_processing,
    )
    from agent_py_agent.tests.test_r4_stop_undeliverable import _retention_after_deadline

    agent, paths, _ = gateway
    claim, repo, old = _bound_request(gateway, _thread(gateway))
    saved = []
    write = operations._stop_receipt_write

    def interrupt_after_prepare(paths, receipt):
        write(paths, receipt)
        if receipt.state == "prepared" and receipt.stop_manifest:
            saved.append(receipt.operation_id)
            raise OSError(errno.EIO, "interrupted before first request fence")

    with monkeypatch.context() as fault:
        fault.setattr(operations, "_stop_receipt_write", interrupt_after_prepare)
        assert _stop(gateway, "first-generation")[0] == 500
    operation_id, = saved
    original_path = _receipt_path(gateway, operation_id)
    prepared = read_json_file(original_path)
    assert prepared["state"] == "prepared" and prepared["stop_manifest"]["stop_requests"] == [claim.request_id]
    if legacy:
        prepared["stop_manifest"].pop("stop_request_generations", None)
        prepared["stop_manifest"].pop("stop_started_at", None)
        write_json_file_atomic(original_path, prepared)
    assert not read_json_file(claim.path).get("tool_stop_fence")

    def advance_runtime(execution):
        assert repo.settle_agent_attempt(agent_run_id=old["agent_run_id"], attempt_id=old["attempt_id"])["settled"]
        new = repo.create_attempt(old["agent_run_id"])
        assert new["attempt_id"] != old["attempt_id"]
        assert GatewayTaskBindingWriter(execution.path, execution.request_id,
            execution_attempt_id=execution.execution_attempt_id).bind_runtime_authority({
                "invocation_run_id": claim.request_id, "task_id": "task", "run_id": "main",
                "agent_run_id": old["agent_run_id"], "attempt_id": new["attempt_id"]})
        return new

    if change == "gateway_reclaim":
        resume = ProviderTransientResume(0, "PROVIDER_RETRY_BLOCKED", agent.conversation_store,
            not_before_at=time.time(), expected_execution_attempt_id=claim.execution_attempt_id,
            expected_lease_epoch=claim.lease_epoch, admission_deferred=True)
        assert requeue_provider_transient_processing(paths, claim.path, claim.request_id, resume)
        successor = claim_request(paths, paths.inbox / claim.path.name)
        assert successor.request_id == claim.request_id and successor.lease_epoch == claim.lease_epoch + 1
        assert successor.execution_attempt_id != claim.execution_attempt_id
        # 原生重排保留了已结束执行的 runtime_authority，只靠旧 DB 身份相等无法认定是旧请求代次。
        assert read_json_file(successor.path)["runtime_authority"]["attempt_id"] == old["attempt_id"]
    else:
        successor = claim
        new = advance_runtime(successor)
    before = kept_bytes(successor.path)
    code, _ = _request(gateway, "GET", f"/control-status/{operation_id}")
    assert code == 200 and _obligations(gateway) == [operation_id]
    operations.drain_stop_obligations(agent, paths)
    assert kept_bytes(successor.path) == before
    if legacy:
        refused = read_json_file(original_path)
        assert refused["state"] != "completed"
        assert not all(refused["result"]["details"]["convergence"]["proofs"].values())
    if change == "gateway_reclaim":
        # 旧代可独立被 DB 栅栏关闭；新认领仍可正式挂载一项新执行。
        new = repo.record_run_creation(owner_id=agent.home_paths.owner_id, conversation_task_id="successor-task",
                                       run_id="successor-run", thread_id=_thread(gateway).thread_id, role="main")
        assert GatewayTaskBindingWriter(successor.path, successor.request_id,
            execution_attempt_id=successor.execution_attempt_id).bind_runtime_authority({
                "invocation_run_id": claim.request_id, "task_id": "successor-task", "run_id": "successor-run",
                "agent_run_id": new["agent_run_id"], "attempt_id": new["attempt_id"]})
    assert repo.create_tool_operation(agent_run_id=new["agent_run_id"], attempt_id=new["attempt_id"],
                                      operation_type="after-recovery")["status"] == "CLAIMED"
    with closing(sqlite3.connect(repo.db_path)) as conn:
        assert conn.execute("SELECT stop_id FROM thread_stop_fences WHERE attempt_id=?", (new["attempt_id"],)).fetchone() is None

    successor_bytes = kept_bytes(successor.path)
    final = _retention_after_deadline(gateway, operation_id)
    assert final["stop_manifest"]["fence_errors"]["request_delivery"] in {
        "original_generation_changed", "original_generation_unproven"}
    assert kept_bytes(successor.path) == successor_bytes


def test_stop_draft_for_queued_request_protects_first_claim_and_late_runtime_binding(gateway, monkeypatch):
    agent, paths, _ = gateway
    thread = _thread(gateway)
    source = _queued(gateway, thread, "first-claim")
    write = operations._stop_receipt_write
    saved = []

    def interrupt_after_prepare(paths, receipt):
        write(paths, receipt)
        if receipt.state == "prepared" and receipt.stop_manifest:
            saved.append(receipt.operation_id)
            raise OSError(errno.EIO, "interrupted before queued request received its fence")

    with monkeypatch.context() as fault:
        fault.setattr(operations, "_stop_receipt_write", interrupt_after_prepare)
        assert _stop(gateway, "queued-before-claim")[0] == 500
    operation_id, = saved
    receipt_path = _receipt_path(gateway, operation_id)
    prepared = kept_bytes(receipt_path)
    manifest = read_json_file(receipt_path)["stop_manifest"]
    assert manifest["stop_request_generations"] == {"first-claim": ["", 0, "", ""]}
    assert manifest["stop_attempts"] == [] and manifest["stop_requests"] == ["first-claim"]
    claim = claim_request(paths, source)
    assert claim and claim.lease_epoch == 1 and not read_json_file(claim.path).get("runtime_authority")
    repo, run = _bind_run(agent, claim, thread)
    before = kept_bytes(claim.path)
    assert _request(gateway, "GET", f"/control-status/{operation_id}")[0] == 200
    assert kept_bytes(claim.path) == before and kept_bytes(receipt_path) == prepared
    operations.drain_stop_obligations(agent, paths)
    stopped = read_json_file(claim.path)
    assert stopped["tool_stop_fence"] == operation_id and stopped["cancel_requested"]
    assert stopped["runtime_authority"]["gateway_execution_attempt_id"] == claim.execution_attempt_id
    with pytest.raises(RuntimeStopFenced):
        repo.create_tool_operation(agent_run_id=run["agent_run_id"], attempt_id=run["attempt_id"], operation_type="late")


def test_expired_runner_inventory_keeps_missing_stop_obligation_discoverable(gateway, monkeypatch):
    agent, paths, _ = gateway
    # 此例验证补证窗口已过的行为；关闭可选晚窗后，下面的故障时钟才会同时越过两个期限。
    monkeypatch.setattr(agent.config, "gateway_stop_late_proof_window_seconds", 0)
    thread = _thread(gateway)
    claim, _, _ = _bound_request(gateway, thread)
    child = agent.subagents.create_run(goal="等待规范提交", parent_id=claim.request_id,
                                      root_id=claim.request_id, depth=1, role="worker")
    saved = []
    write = operations._stop_receipt_write

    def interrupt_after_executing(paths, receipt):
        write(paths, receipt)
        if receipt.state == "executing" and not saved:
            saved.append(receipt.operation_id)
            raise OSError(errno.EIO, "interrupted before first cancellation")

    with _hold_pending_write(agent.subagents, child, monkeypatch), monkeypatch.context() as fault:
        fault.setattr(operations, "_stop_receipt_write", interrupt_after_executing)
        assert _stop(gateway, "expired-runner-first-delivery")[0] == 500
    operation_id, = saved
    path = _receipt_path(gateway, operation_id)
    receipt = read_json_file(path)
    manifest = receipt["stop_manifest"]
    assert receipt["state"] == "executing" and manifest["acted"] is None
    assert manifest["late_proof_window_seconds"] == 0
    assert manifest["pending_runner_freeze"] is True and manifest["stop_requests"] == [claim.request_id]
    sidecar = paths.root / "stop_obligations" / (operation_id + ".json")
    sidecar.unlink()
    monkeypatch.setattr(stop_convergence, "_INDEXES", {})
    monkeypatch.setattr(stop_convergence, "STOP_CONVERGENCE_DEADLINE_SECONDS", 0)
    reads = _track_inventory_reads(agent, monkeypatch)
    before = kept_bytes(path), kept_bytes(claim.path)
    assert stop_convergence.due_stop_obligations(paths)[0] == []
    code, projected = _request(gateway, "GET", f"/control-status/{operation_id}")
    assert code == 200 and projected["control_state"] == "physical_exit_unconfirmed"
    assert (kept_bytes(path), kept_bytes(claim.path)) == before and reads == []
    assert sidecar.is_file() and stop_convergence.due_stop_obligations(paths)[0] == [operation_id]
    assert not read_json_file(claim.path).get("cancel_requested")
    operations.drain_stop_obligations(agent, paths)
    driven = read_json_file(path)
    assert read_json_file(claim.path)["cancel_requested"] and driven["stop_manifest"]["acted"]["requests"] == [claim.request_id]
    assert driven["state"] == "physical_exit_unconfirmed" and driven["stop_manifest"]["pending_runner_freeze"]
    assert not driven["result"]["details"]["convergence"]["proofs"]["physical_exit"] and reads == []


def test_truncated_empty_freeze_recovers_without_stopping_later_input(gateway, monkeypatch):
    from agent_py_agent.agent.runtime_errors import DataCorruptionError
    from agent_py_agent.tests.test_r4_c14_stop_queue_freeze import _ask

    agent, paths, _ = gateway
    _thread(gateway)
    others = [_ask(gateway, f"other-queue-{i}", f"other-session-{i}") for i in range(2)]
    original_write = operations._stop_receipt_write
    failed = []

    def interrupt_executing(paths, receipt):
        if receipt.state == "executing" and not failed:
            failed.append(receipt.operation_id)
            raise OSError(errno.EIO, "interrupted before executing receipt publication")
        return original_write(paths, receipt)

    from agent_py_agent.agent.gateway_parts import request_active_index

    def _unreadable_shards(inbox, shards, *, limit=None, include_pending=False, include_cold=False, stop_deadline=None):
        return request_active_index.ActiveShardRead((), (), "STATUS_ACTIVE_INDEX_UNREADABLE")

    with monkeypatch.context() as fault:
        fault.setattr(request_active_index, "read_active_shards", _unreadable_shards)
        fault.setattr(stop_convergence, "_STOP_MANIFEST_TARGET_LIMIT_RECORDS", 1)
        fault.setattr(operations, "_stop_receipt_write", interrupt_executing)
        assert _stop(gateway, "empty-truncated-stop")[0] == 500

    operation_id, = failed
    receipt_path = _receipt_path(gateway, operation_id)
    prepared = read_json_file(receipt_path)
    assert prepared["state"] == "prepared"
    original_scope = prepared["stop_manifest"]
    assert original_scope["complete"] is False and not any(original_scope["candidates"].values())
    assert original_scope["acted"] is None and original_scope["stop_requests"] == []
    assert _obligations(gateway) == [operation_id]

    for witness in ("stop_started_at", "stop_request_generations"):
        forged = {**original_scope}
        del forged[witness]
        with pytest.raises(DataCorruptionError):
            operations.GatewayControlOperationReceipt.from_dict({**prepared, "stop_manifest": forged})

    later = _ask(gateway, "later-after-empty-stop")
    preserved = {path: kept_bytes(path) for path in [*others, later]}
    code, replay = _stop(gateway, "empty-truncated-stop")
    assert code == 202 and replay["operation_id"] == operation_id
    assert replay["control_state"] == "physical_exit_unconfirmed"
    code, replay = _request(gateway, "GET", f"/control-status/{operation_id}")
    assert code == 200 and replay["operation_id"] == operation_id
    assert replay["control_state"] == "physical_exit_unconfirmed" and replay["delivery_status"] == "unknown"
    facts = replay["details"]["convergence"]
    assert facts["manifest_complete"] is False and facts["proofs"] == dict.fromkeys(_ALL_PROVEN, False)
    operations.drain_stop_obligations(agent, paths)
    assert not _obligations(gateway)
    assert read_json_file(receipt_path)["stop_manifest"]["candidates"] == original_scope["candidates"]
    assert all(kept_bytes(path) == before for path, before in preserved.items())
