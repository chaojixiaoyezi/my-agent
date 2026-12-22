"""S1-4：stop 首次受理冻结目标、GET 只读、同 ID 只推进冻结目标、四项退出证明与停止义务车道。"""
from __future__ import annotations

import json
import threading
import time
from http.client import HTTPConnection
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.adapter.manager import (
    GatewayAskSubmission,
    _control_submission_needs_watcher,
    _validate_control_receipt_submission,
)
from agent_py_agent.agent.conversation.control_commands import ConversationControlResult
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import control_operation_service as operations
from agent_py_agent.agent.gateway_parts import control_service, stop_convergence
from agent_py_agent.agent.gateway_parts.client_credentials import GatewayClientCredentials
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.cli.chat_parts.tui_control_delivery import (
    TuiControlOperationEntry,
    TuiControlOperationReconciler,
)

_ALL_PROVEN = {"cancel_delivered": True, "physical_exit": True, "terminal_committed": True, "capacity_released": True}


def short_idle_stop_wait(monkeypatch):
    """首次停止的冻结、送达、记账仍有产品的 2 秒；只把送达之后空等退场的时间缩到 0.2 秒，进行中的用例不必空等 2 秒。"""
    converge, product_wait = operations._converge_stop_locked, stop_convergence.STOP_FIRST_CONVERGENCE_WAIT_SECONDS

    def converge_soon(*args, wait_seconds, **kwargs):
        # 用例自己改过首次等待的，照它给的等。
        if product_wait == stop_convergence.STOP_FIRST_CONVERGENCE_WAIT_SECONDS:
            wait_seconds = min(wait_seconds, 0.2)
        return converge(*args, wait_seconds=wait_seconds, **kwargs)

    monkeypatch.setattr(operations, "_converge_stop_locked", converge_soon)


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    short_idle_stop_wait(monkeypatch)
    agent = SimpleAgent(AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False), tmp_path)
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    server = GatewayHTTPServer(0, paths, params=GatewayHTTPServerParams(agent=agent))
    server.start()
    try:
        yield agent, paths, server
    finally:
        server.stop()


def _request(gateway, method, route, body=None):
    agent, _, server = gateway
    headers = {"Content-Type": "application/json", "X-User-Id": "u-1", "X-Channel": "feishu",
               "X-Conversation-Id": "c-1", **GatewayClientCredentials(agent.home_paths.root).headers()}
    data = None if body is None else json.dumps({"conversation_id": "c-1", **body}).encode()
    connection = HTTPConnection("127.0.0.1", server.server.server_address[1], timeout=10)
    try:
        connection.request(method, route, data, headers)
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


def _stop(gateway, message_id):
    return _request(gateway, "POST", "/client/turn-stop", {"message_id": message_id})


def _thread(gateway):
    agent, _, _ = gateway
    return agent.conversation_store.threads.get_or_create({
        "channel": "feishu", "channel_conversation_id": "c-1", "channel_user_id": "u-1",
        "canonical_user_id": "u-1", "owner_id": agent.home_paths.owner_id,
        "owner_home": str(agent.home_paths.owner_home_dir),
    })


def _queued(gateway, thread, request_id):
    _, paths, _ = gateway
    path = paths.inbox / f"{request_id}.json"
    write_json_file_atomic(path, {
        "id": request_id, "kind": "ask", "status": "pending", "goal": "queued turn",
        "user_id": "u-1", "conversation_thread_id": thread.thread_id,
        "conversation": {"channel": "feishu", "channel_conversation_id": "c-1",
                         "channel_user_id": "u-1", "canonical_user_id": "u-1"},
    })
    return path


def _receipt_path(gateway, operation_id):
    return operations.gateway_control_operation_path(gateway[1], operation_id)


def _settled(gateway, path):
    terminal = read_json_file(gateway[1].terminal / path.name)
    return not path.exists() and terminal["terminal_response"]["status"] == "cancelled"


def _obligations(gateway):
    return sorted(path.stem for path in (gateway[1].root / "stop_obligations").glob("*.json"))


def _hold_queued_settlement(monkeypatch):
    """让停止方暂不发表排队终态，模拟分发车道尚未领取时的进行中窗口；返回恢复函数。"""
    original = stop_convergence.settle_marked_queued_stops
    monkeypatch.setattr(stop_convergence, "settle_marked_queued_stops", lambda *_args: None)
    return lambda: monkeypatch.setattr(stop_convergence, "settle_marked_queued_stops", original)


def test_frozen_scope_admits_only_first_acceptance_candidates_and_collects_acted():
    manifest = {"candidates": {"requests": ["r-1"], "roots": ["t-1"], "turns": [["th-1", "turn-1"]],
                               "processes": ["p-1"]}}
    assert stop_convergence.stop_target_allowed("requests", "late") and stop_convergence.allowed_stop_process_ids() is None
    with stop_convergence.stop_targets_scope(manifest) as targets:
        assert stop_convergence.stop_target_allowed("requests", "r-1")
        assert not stop_convergence.stop_target_allowed("requests", "late")
        assert stop_convergence.stop_root_allowed("t-1") and stop_convergence.stop_root_allowed("r-1")
        assert not stop_convergence.stop_root_allowed("late-root")
        assert stop_convergence.stop_target_allowed("turns", "turn-1")
        assert not stop_convergence.stop_target_allowed("turns", "late-turn")
        assert stop_convergence.allowed_stop_process_ids() == frozenset({"p-1"})
        # 冻结之后才出现的请求与根任务在原停止入口就被拒绝，不写任何取消标记。
        late = control_service._GatewayRequestRecord(None, {"id": "late"})
        marked, message, committed = control_service._mark_request_stopping_locked(late, SimpleNamespace())
        assert (marked, committed) == (False, {}) and "本次未向它投递取消" in message
        refused = control_service._stop_active_task(object(), late, SimpleNamespace())
        assert not refused.ok and "首次受理之后" in refused.message
        stop_convergence.note_stop_target("requests", "r-1")
        stop_convergence.note_stop_target("roots", "t-1")
    assert stop_convergence.acted_lists(targets) == {"requests": ["r-1"], "roots": ["t-1"], "turns": [],
                                                     "processes": []}
    assert stop_convergence.allowed_stop_process_ids() is None


def test_stop_manifest_validation_is_strict():
    manifest = {"schema": stop_convergence.STOP_MANIFEST_SCHEMA, "frozen_at": time.time(), "complete": True,
                "thread_ids": ["th-1"], "acted": None,
                "candidates": {"requests": ["r-1"], "roots": [], "turns": [["th-1", "turn-1"]], "processes": []}}
    stop_convergence.validate_stop_manifest(manifest)
    stop_convergence.validate_stop_manifest({**manifest, "acted_partial": True, "acted": {
        "requests": ["r-1"], "roots": [], "turns": [], "processes": []}})
    for broken in ({**manifest, "extra": 1}, {**manifest, "acted_partial": "yes"},
                   {**manifest, "candidates": {**manifest["candidates"], "turns": ["turn-1"]}},
                   {**manifest, "schema": "other"}):
        with pytest.raises(DataCorruptionError):
            stop_convergence.validate_stop_manifest(broken)


def test_queued_stop_commits_its_frozen_target_and_completes_on_first_post(gateway):
    path = _queued(gateway, _thread(gateway), "q-first")
    code, body = _stop(gateway, "stop-first")
    assert code == 200 and body["control_state"] == "completed", body
    assert body["convergence"]["proofs"] == _ALL_PROVEN and body["queued_cancelled"] == 1
    assert _settled(gateway, path)
    stored = read_json_file(_receipt_path(gateway, body["operation_id"]))
    assert stored["stop_manifest"]["candidates"]["requests"] == ["q-first"]
    assert stored["stop_manifest"]["acted"]["requests"] == ["q-first"] and stored["stop_manifest"]["complete"]
    assert _obligations(gateway) == []


def test_replay_cannot_count_an_unselected_followup_terminal_as_stopped(gateway):
    agent, paths, _ = gateway
    thread = _thread(gateway)
    original = _queued(gateway, thread, "original")
    followup = _queued(gateway, thread, "followup")
    scope = control_service.GatewayControlScope("u-1", "feishu", "c-1", metadata={
        "expected_turn_id": original.stem, "stop_scope": "thread", "target_thread_ids": [thread.thread_id],
    })
    frozen = stop_convergence.freeze_stop_manifest(agent, paths, scope, prepare_fence=True)
    assert frozen["candidates"]["requests"] == [followup.stem, original.stem]
    assert frozen["stop_requests"] == [original.stem]
    # 同一会话另一条命令随后结清了两个请求，首次冻结的精确停止只能核验自己选中的那个。
    code, body = _stop(gateway, "whole-thread")
    assert code == 200 and body["control_state"] == "completed" and _settled(gateway, followup)
    observed = stop_convergence.evidence_stop_targets(agent, paths, scope, frozen)
    assert observed["requests"] == [original.stem]


def test_get_never_rewrites_a_pending_stop_and_the_lane_converges_it(gateway, monkeypatch):
    agent, paths, _ = gateway
    path = _queued(gateway, _thread(gateway), "q-lane")
    release = _hold_queued_settlement(monkeypatch)
    code, body = _stop(gateway, "stop-lane")
    operation_id = body["operation_id"]
    assert code == 202 and body["control_state"] == "stop_convergence_pending", body
    assert body["convergence"]["pending"] == [
        {"kind": "request", "id": "q-lane", "missing": ["terminal_committed", "capacity_released"],
         "reasons": ["original_terminal_unverified", "inbox_record_present"]}]
    assert _obligations(gateway) == [operation_id]
    before = _receipt_path(gateway, operation_id).read_bytes()

    code, polled = _request(gateway, "GET", f"/control-status/{operation_id}")
    assert code == 200 and polled["control_state"] == "stop_convergence_pending"
    assert _stop(gateway, "stop-lane")[1]["control_state"] == "stop_convergence_pending"
    # GET 与没有新证据的同 ID 重试都不改写回执。
    assert _receipt_path(gateway, operation_id).read_bytes() == before

    release()
    operations.drain_stop_obligations(agent, paths)
    code, polled = _request(gateway, "GET", f"/control-status/{operation_id}")
    assert code == 200 and polled["control_state"] == "completed"
    assert polled["details"]["convergence"]["proofs"] == _ALL_PROVEN
    assert _settled(gateway, path) and _obligations(gateway) == []


def test_deadline_turns_pending_into_unconfirmed_without_restopping(gateway, monkeypatch):
    agent, paths, _ = gateway
    monkeypatch.setattr(agent.config, "gateway_stop_late_proof_window_seconds", 0)
    path = _queued(gateway, _thread(gateway), "q-deadline")
    release = _hold_queued_settlement(monkeypatch)
    code, body = _stop(gateway, "stop-deadline")
    assert code == 202 and body["control_state"] == "stop_convergence_pending", body
    monkeypatch.setattr(stop_convergence, "STOP_CONVERGENCE_DEADLINE_SECONDS", 0.0)
    operations.drain_stop_obligations(agent, paths)
    code, polled = _request(gateway, "GET", f"/control-status/{body['operation_id']}")
    assert code == 200 and polled["control_state"] == "physical_exit_unconfirmed"
    assert polled["error_code"] == "STOP_PHYSICAL_EXIT_UNCONFIRMED" and polled["delivery_status"] == "accepted"
    assert "/status" not in polled["message"] and "退出无法确认" in polled["message"]
    assert "决定" in polled["message"]
    assert _obligations(gateway) == [] and read_json_file(path)["cancel_requested"] is True

    # 之后证明成立时，同 ID 重试只复核冻结目标并升级为 completed。
    release()
    code, retried = _stop(gateway, "stop-deadline")
    assert code == 200 and retried["control_state"] == "completed" and _settled(gateway, path)


def test_retry_of_an_abandoned_first_stop_never_touches_a_later_request(gateway, monkeypatch):
    thread = _thread(gateway)
    early = _queued(gateway, thread, "q-early")
    original = operations.execute_gateway_conversation_control
    failures = [RuntimeError("first stop ended midway")]

    def flaky(*args, **kwargs):
        if failures:
            raise failures.pop()
        return original(*args, **kwargs)

    monkeypatch.setattr(operations, "execute_gateway_conversation_control", flaky)
    code, body = _stop(gateway, "stop-abandoned")
    assert code == 202 and body["control_state"] == "executing", body
    stored = read_json_file(_receipt_path(gateway, body["operation_id"]))
    assert stored["stop_manifest"]["acted"] is None
    assert stored["stop_manifest"]["candidates"]["requests"] == ["q-early"]

    later = _queued(gateway, thread, "q-later")
    code, retried = _stop(gateway, "stop-abandoned")
    assert code == 200 and retried["control_state"] == "completed", retried
    assert _settled(gateway, early)
    assert later.exists() and not read_json_file(later).get("cancel_requested")


def test_legacy_executing_stop_is_projected_by_get_and_persisted_only_by_post(gateway):
    _queued(gateway, _thread(gateway), "q-legacy")
    code, body = _stop(gateway, "stop-legacy")
    assert code == 200
    receipt_path = _receipt_path(gateway, body["operation_id"])
    legacy = read_json_file(receipt_path)
    legacy.pop("stop_manifest")
    legacy.update(state="executing", result={}, error={})
    write_json_file_atomic(receipt_path, legacy)
    before = receipt_path.read_bytes()

    code, polled = _request(gateway, "GET", f"/control-status/{body['operation_id']}")
    assert code == 200 and polled["control_state"] == "physical_exit_unconfirmed"
    assert polled["details"]["convergence"]["manifest_complete"] is False
    assert "决定" in polled["message"]
    assert receipt_path.read_bytes() == before

    code, retried = _stop(gateway, "stop-legacy")
    assert code == 202 and retried["control_state"] == "physical_exit_unconfirmed"
    stored = read_json_file(receipt_path)
    assert stored["state"] == "physical_exit_unconfirmed" and "stop_manifest" not in stored
    assert stored["result"]["error_code"] == "STOP_PHYSICAL_EXIT_UNCONFIRMED"


def test_convergence_states_belong_only_to_stop_receipts(gateway):
    _thread(gateway)
    code, status = _request(gateway, "POST", "/control", {"command": "/verbose on", "metadata": {"message_id": "v-1"}})
    assert code == 200 and status["control_state"] == "completed", status
    status_receipt = read_json_file(_receipt_path(gateway, status["operation_id"]))
    with pytest.raises(DataCorruptionError):
        operations.GatewayControlOperationReceipt.from_dict({**status_receipt, "state": "stop_convergence_pending"})
    _queued(gateway, _thread(gateway), "q-valid")
    stop_receipt = read_json_file(_receipt_path(gateway, _stop(gateway, "stop-valid")[1]["operation_id"]))
    with pytest.raises(DataCorruptionError):
        operations.GatewayControlOperationReceipt.from_dict({**status_receipt,
                                                             "stop_manifest": stop_receipt["stop_manifest"]})
    pending = {**stop_receipt, "state": "stop_convergence_pending"}
    operations.GatewayControlOperationReceipt.from_dict(pending)
    with pytest.raises(DataCorruptionError):
        operations.GatewayControlOperationReceipt.from_dict({key: value for key, value in pending.items()
                                                             if key != "stop_manifest"})


def test_obligation_ledger_is_durable_due_backed_off_and_settled(tmp_path, monkeypatch):
    monkeypatch.setattr(stop_convergence, "_INDEXES", {})
    monkeypatch.setattr(stop_convergence, "_WAKERS", {})
    paths = SimpleNamespace(root=tmp_path / "spool")
    woken = []
    unregister = stop_convergence.register_stop_obligation_waker(paths, lambda: woken.append(True))
    assert stop_convergence.stop_watermark()["open_obligations"] is None
    assert stop_convergence.note_stop_obligation(paths, "op-a") and woken == [True]
    now = time.time()
    assert stop_convergence.due_stop_obligations(paths, now=now) == (["op-a"], 0.0)
    stop_convergence.defer_stop_obligation(paths, "op-a", now=now)
    stop_convergence.defer_stop_obligation(paths, "op-a", now=now)
    assert stop_convergence.due_stop_obligations(paths, now=now) == ([], pytest.approx(0.5))
    assert stop_convergence.stop_watermark()["open_obligations"] == 1

    # 重启后新索引从耐久账补读：旧义务一律立即到期；读不出的义务文件直接丢弃。
    (paths.root / "stop_obligations" / "op-bad.json").write_text("{", encoding="utf-8")
    monkeypatch.setattr(stop_convergence, "_INDEXES", {})
    assert stop_convergence.due_stop_obligations(paths, now=now)[0] == ["op-a"]
    assert not (paths.root / "stop_obligations" / "op-bad.json").exists()
    stop_convergence.settle_stop_obligation(paths, "op-a")
    assert stop_convergence.due_stop_obligations(paths, now=now) == ([], None)
    unregister()
    assert stop_convergence.note_stop_obligation(paths, "op-b") and woken == [True]


def _reconciler(tmp_path, *, submit, status, events):
    stop_event = threading.Event()
    stop_event.set()
    return TuiControlOperationReconciler(
        path=tmp_path / "control-outbox.json", submit=submit, status=status,
        on_restore=lambda entry: events.append(("restore", entry.message_id)),
        on_complete=lambda entry, result: events.append(("complete", entry.message_id, result.control_state)),
        on_terminal_unknown=lambda entry, result: events.append(("unknown", entry.message_id)),
        on_conflict=lambda entry: events.append(("conflict", entry.message_id)),
        on_error=lambda error: events.append(("error", type(error).__name__)),
        stop_event=stop_event, initial_delay=0.01, maximum_delay=0.02,
    )


@pytest.mark.parametrize(("delivery_status", "expected_warnings"), [
    ("accepted", []),
    ("unknown", [("error", "RuntimeError")]),
])
def test_tui_keeps_a_pending_stop_row_and_finishes_unconfirmed_once(tmp_path, delivery_status, expected_warnings):
    events: list[tuple[str, ...]] = []
    polled: list[str] = []

    def submit(_entry):
        return ConversationControlResult(
            "stop", delivery_status == "accepted", "正在核实停止进度。",
            operation_id="gwctl-stop", control_state="stop_convergence_pending",
            delivery_status=delivery_status,
        )

    def status(operation_id):
        polled.append(operation_id)
        return ConversationControlResult("stop", True, "仍有 1 项退出未能在期限内确认。",
                                         operation_id=operation_id, control_state="physical_exit_unconfirmed")

    reconciler = _reconciler(tmp_path, submit=submit, status=status, events=events)
    entry = TuiControlOperationEntry(message_id="control-stop", command_text="/stop", command_kind="stop")
    reconciler.enqueue(entry)
    reconciler._reconcile_one(entry)
    rows = reconciler._read_entries()
    assert list(rows) == ["control-stop"] and rows["control-stop"].operation_id == "gwctl-stop"
    assert events == expected_warnings
    reconciler._reconcile_one(rows["control-stop"])
    assert polled == ["gwctl-stop"] and reconciler._read_entries() == {}
    assert events == [*expected_warnings, ("complete", "control-stop", "physical_exit_unconfirmed")]


def test_tui_uncertain_stop_has_one_history_reply(tmp_path, monkeypatch):
    from agent_py_agent.cli.chat_parts.tui_actions import _ensure_control_operation_reconciler
    from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime

    lines = []
    runtime = TuiRuntime("stop-session")
    monkeypatch.setattr(runtime, "write_console", lines.append)
    params = SimpleNamespace(tui_runtime=runtime, agent=SimpleNamespace(), use_gateway=True, paths=SimpleNamespace(root=tmp_path),
                             current_session_id="stop-session", stop_event=None)
    worker = _ensure_control_operation_reconciler(params)
    monkeypatch.setattr(worker, "_ensure_worker_started", lambda: None)
    worker.status = lambda op: ConversationControlResult(
        "stop", False, "原停止结果无法确认。", operation_id=op, control_state="terminal_unknown", delivery_status="unknown",
    )
    entry = TuiControlOperationEntry("stop-request", "/stop", "stop", operation_id="op")
    worker.enqueue(entry)
    worker._reconcile_one(entry)
    worker._reconcile_one(entry)
    assert lines == ["原停止结果无法确认。"] and not worker._read_entries()


@pytest.mark.parametrize(("state", "watched"), [("stop_convergence_pending", True),
                                                ("physical_exit_unconfirmed", False)])
def test_adapter_accepts_stop_convergence_receipts(state, watched):
    submission = GatewayAskSubmission(request_id="", status="control", kind="stop", operation_id="gwctl-x",
                                      receipt_id="gwctl-x", control_state=state, delivery_status="accepted")
    _validate_control_receipt_submission(submission)
    assert _control_submission_needs_watcher(submission) is watched
