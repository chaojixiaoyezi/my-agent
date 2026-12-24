import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event

import pytest

from agent_py_agent.agent.gateway_parts import control_operation_service as operations
from agent_py_agent.agent.gateway_parts import control_service, io
from agent_py_agent.agent.gateway_parts.io import gateway_turn_transition, read_json_file
from agent_py_agent.agent.gateway_parts.request_binding import persist_gateway_request_task_binding
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.test_r4_stop_prepared_recovery import _bound_request
from agent_py_agent.tests.test_stop_convergence_state_machine import (
    _receipt_path,
    _request,
    _stop,
    _thread,
)
from agent_py_agent.tests.test_stop_convergence_state_machine import gateway as gateway


@pytest.fixture(autouse=True)
def _private_gateway(tmp_path, monkeypatch):
    monkeypatch.setenv("MY_AGENT_HOME", str(tmp_path / "gateway-home"))


@pytest.mark.parametrize("replace_generation", [False, True])
def test_frozen_request_lock_returns_same_operation_and_never_stops_successor(gateway, monkeypatch, replace_generation):
    _agent, paths, _server = gateway
    claim, _repo, _run = _bound_request(gateway, _thread(gateway))
    prepared = Event()
    original = operations._stop_receipt_write
    def capture(paths, receipt):
        original(paths, receipt)
        if receipt.state == "prepared" and receipt.stop_manifest:
            prepared.set()
    monkeypatch.setattr(operations, "_stop_receipt_write", capture)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with gateway_turn_transition(paths, claim.request_id):
            post = pool.submit(_stop, gateway, "request-turn-lock")
            assert prepared.wait(5)
            code, first = post.result(timeout=0.75)
            assert code in {200, 202} and first["control_state"] == "prepared", first
            op = first["operation_id"]
            snapshot = read_json_file(_receipt_path(gateway, op))["stop_manifest"]
            assert snapshot["stop_requests"] == [claim.request_id]
            assert snapshot["pending_first_delivery"] is True
            assert first["delivery_status"] == "unknown"
            assert not read_json_file(claim.path).get("cancel_requested")
            with operations.try_gateway_control_operation_transition(paths, op) as acquired:
                assert acquired
            code, duplicate = _stop(gateway, "request-turn-lock")
            assert code in {200, 202} and duplicate["operation_id"] == op
            assert duplicate["control_state"] == "prepared"
            get_code, observed = _request(gateway, "GET", f"/control-status/{op}")
            assert get_code == 200 and observed["control_state"] == "prepared"
        if replace_generation:
            from agent_py_agent.agent.gateway_parts.queue_service import claim_request
            from agent_py_agent.agent.gateway_parts.recovery import (
                ProviderTransientResume,
                requeue_provider_transient_processing,
            )

            resume = ProviderTransientResume(0, "PROVIDER_RETRY_BLOCKED", _agent.conversation_store,
                not_before_at=time.time(), expected_execution_attempt_id=claim.execution_attempt_id,
                expected_lease_epoch=claim.lease_epoch, admission_deferred=True)
            assert requeue_provider_transient_processing(paths, claim.path, claim.request_id, resume)
            successor = claim_request(paths, paths.inbox / claim.path.name)
            assert successor.lease_epoch == claim.lease_epoch + 1
            assert successor.execution_attempt_id != claim.execution_attempt_id
        code, recovered = _stop(gateway, "request-turn-lock")
        assert code in {200, 202} and recovered["operation_id"] == op
        current = read_json_file(claim.path)
        assert bool(current.get("tool_stop_fence")) is (not replace_generation), (current, recovered)
        assert bool(current.get("cancel_requested")) is (not replace_generation), (current, recovered)
        stored = read_json_file(_receipt_path(gateway, op))
        assert stored["stop_manifest"]["stop_request_generations"] == snapshot["stop_request_generations"]
        if replace_generation:
            assert stored["state"] != "completed" and stored["stop_manifest"]["complete"] is False


def test_expired_request_publish_never_delivers_even_if_turn_lock_now_free(gateway, monkeypatch):
    claim, _, _ = _bound_request(gateway, _thread(gateway))
    _, paths, _ = gateway
    with gateway_turn_transition(paths, claim.request_id):
        code, prepared = _stop(gateway, "expire-original-stop")
        assert code in {200, 202} and prepared["control_state"] == "prepared"
    monkeypatch.setattr(operations, "_stop_deadline_origin", lambda manifest: 1.0)
    code, final = _stop(gateway, "expire-original-stop")
    assert code in {200, 202} and final["control_state"] == "physical_exit_unconfirmed", final
    stored = read_json_file(_receipt_path(gateway, prepared["operation_id"]))
    assert stored["stop_manifest"]["fence_errors"]["request_publish"] == "request_lock_busy_at_deadline"
    assert not stored["stop_manifest"].get("pending_first_delivery")
    assert stored["result"]["details"]["convergence"]["proofs"]["cancel_delivered"] is False
    assert not read_json_file(claim.path).get("cancel_requested")
    assert not read_json_file(claim.path).get("tool_stop_fence")


def test_original_request_delivery_returns_while_turn_taken_after_fence(gateway, monkeypatch):
    _, paths, _ = gateway
    claim, _, _ = _bound_request(gateway, _thread(gateway))
    signed, held, release = Event(), Event(), Event()
    original = operations._stop_receipt_write

    def hold_for_effect():
        assert signed.wait(5)
        with gateway_turn_transition(paths, claim.request_id):
            held.set()
            assert release.wait(8)

    def first_executing(paths, receipt):
        original(paths, receipt)
        if receipt.state == "executing" and not signed.is_set():
            signed.set()
            assert held.wait(5)

    monkeypatch.setattr(operations, "_stop_receipt_write", first_executing)
    with ThreadPoolExecutor(max_workers=2) as pool:
        worker = pool.submit(hold_for_effect)
        post = pool.submit(_stop, gateway, "busy-after-fence")
        try:
            assert held.wait(5)
            code, pending = post.result(timeout=1)
            assert code in {200, 202} and pending["control_state"] == "stop_convergence_pending", pending
            stored = read_json_file(_receipt_path(gateway, pending["operation_id"]))
            assert stored["stop_manifest"]["pending_first_delivery"] and not stored["stop_manifest"].get("acted_partial")
            assert read_json_file(claim.path)["tool_stop_fence"] == pending["operation_id"]
            assert not read_json_file(claim.path).get("cancel_requested")
        finally:
            release.set()
            worker.result(timeout=2)
    code, after = _stop(gateway, "busy-after-fence")
    assert code in {200, 202} and after["operation_id"] == pending["operation_id"]
    assert read_json_file(claim.path)["cancel_requested"] is True


@pytest.fixture()
def _legacy_kept_files():
    with kept_files.writable_process_scope(False):
        yield


@pytest.mark.parametrize("stage", ["publish", "cancel"])
def test_linked_stop_retries_only_original_when_canonical_request_json_is_busy(
    _legacy_kept_files, gateway, monkeypatch, stage,
):
    agent, paths, _ = gateway
    thread = _thread(gateway)
    claim, _, run = _bound_request(gateway, thread)
    agent.conversation_store.tasks.bind({"task_id": "task", "thread_id": thread.thread_id, "status": "active"})
    assert persist_gateway_request_task_binding(claim.path, claim.request_id, thread_id=thread.thread_id,
                                                task_id="task", task_path="")
    generation = [claim.execution_attempt_id, claim.lease_epoch, run["agent_run_id"], run["attempt_id"]]
    arm, held, denied, release = Event(), Event(), Event(), Event()
    writes = []
    original_write, original_mark = operations._stop_receipt_write, control_service._mark_request_stopping_locked
    original_try, original_note = io.try_locked_file_transition, control_service.note_stop_target

    def take_only_request_json_lock():
        assert arm.wait(8)
        with io.locked_file_transition(claim.path):
            held.set()
            assert release.wait(12)

    def before_attempt():
        if not arm.is_set():
            arm.set()
            assert held.wait(8)

    def remember_draft(paths, receipt):
        original_write(paths, receipt)
        if stage == "publish" and receipt.state == "prepared" and receipt.stop_manifest:
            before_attempt()

    def mark_after_turn_is_owned(*args, **kwargs):
        if stage == "cancel":
            before_attempt()
        return original_mark(*args, **kwargs)

    @contextmanager
    def observe_true_try_result(path, **options):
        with original_try(path, **options) as acquired:
            if path == claim.path and not acquired:
                denied.set()
            yield acquired

    def remember_committed(kind, key):
        original_note(kind, key)
        if kind == "requests" and key == claim.request_id:
            writes.append(key)

    monkeypatch.setattr(operations, "_stop_receipt_write", remember_draft)
    monkeypatch.setattr(control_service, "_mark_request_stopping_locked", mark_after_turn_is_owned)
    monkeypatch.setattr(io, "try_locked_file_transition", observe_true_try_result)
    monkeypatch.setattr(control_service, "note_stop_target", remember_committed)
    message = "original-linked-json-busy"
    with ThreadPoolExecutor(max_workers=2) as pool:
        writer = pool.submit(take_only_request_json_lock)
        try:
            first = pool.submit(_stop, gateway, message)
            assert denied.wait(8), "持有的是原请求 JSON 的 G，实际更新必须亲见其真实拒入"
            code, pending = first.result(timeout=3)
            assert code in {200, 202} and pending["control_state"] in {"prepared", "stop_convergence_pending"}, pending
            op = pending["operation_id"]
            saved = io.read_json_file(_receipt_path(gateway, op))
            manifest = saved["stop_manifest"]
            assert manifest["stop_request_generations"][claim.request_id] == generation
            assert manifest["pending_first_delivery"] and not manifest.get("acted_partial")
            assert not writes and not release.is_set()
            get_code, observed = _request(gateway, "GET", f"/control-status/{op}")
            assert get_code == 200 and observed["control_state"] == pending["control_state"]
            with operations.try_gateway_control_operation_transition(paths, op) as acquired:
                assert acquired
            if stage == "publish":
                # 已冻结的首次围栏忙，同 ID POST 只能重试磁盘上的同一清单。
                code, replay = pool.submit(_stop, gateway, message).result(timeout=3)
                assert code in {200, 202} and replay["operation_id"] == op and replay["control_state"] == "prepared"
        finally:
            release.set()
            writer.result(timeout=3)
    code, recovered = _stop(gateway, message)
    assert code in {200, 202} and recovered["operation_id"] == op
    current = io.read_json_file(claim.path)
    assert current["tool_stop_fence"] == op and current["cancel_requested"] is True
    assert writes == [claim.request_id]
    done = io.read_json_file(_receipt_path(gateway, op))["stop_manifest"]
    assert done["stop_request_generations"][claim.request_id] == generation
