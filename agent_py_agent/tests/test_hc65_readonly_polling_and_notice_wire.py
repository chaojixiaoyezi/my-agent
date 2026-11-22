"""恢复投影与 Gateway 通知真实读口的锁交错和副作用回归。"""
from __future__ import annotations

import http.client
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
from test_opus60_p1_view_purity import _ReadAudit
from test_takeover_p1_notice_wire import append, bind
from test_takeover_p1_notice_wire import gateway as gateway

from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.gateway_parts import recovery_pending_index as recovery
from agent_py_agent.agent.gateway_parts.input_delivery_service import (
    reconcile_gateway_input_receipts,
)


def test_recovery_read_cold_root_and_writer_gate(tmp_path):
    root = tmp_path / "untouched"
    index = recovery.RecoveryPendingIndex(root)
    for read in (index.page, index.caught_up, index.quarantined_count, index.quarantined_page):
        with pytest.raises(recovery.ProjectionReadUnavailableError):
            read("receipt")
    assert not root.exists()

    version = index.begin("receipt", "original")
    with locked_json_path(index.path):
        visible = {p: (p.stat().st_mode, p.stat().st_mtime_ns, p.read_bytes())
                   for p in index.path.parent.iterdir()}
        with ThreadPoolExecutor(1) as pool:
            reader = recovery.RecoveryPendingIndex(root)
            assert pool.submit(reader.page, "receipt").result(timeout=1) == (("original", version),)
            assert pool.submit(reader.caught_up, "receipt").result(timeout=1) is False
        assert set(index.path.parent.iterdir()) == set(visible)
        for path, expected in visible.items():
            assert (path.stat().st_mode, path.stat().st_mtime_ns, path.read_bytes()) == expected


def test_recovery_read_retains_unavailable_rollback_state_without_writes(tmp_path):
    index = recovery.RecoveryPendingIndex(tmp_path)
    index.begin("terminal", "existing")
    with index.connect() as writer:
        writer.execute("UPDATE entries SET pending=0")
        files = {p.name: p.stat().st_mtime_ns for p in index.path.parent.iterdir()}
        with pytest.raises(recovery.ProjectionReadUnavailableError):
            index.page("terminal")
        assert {p.name: p.stat().st_mtime_ns for p in index.path.parent.iterdir()} == files
        writer.rollback()
    assert index.page("terminal")[0][0] == "existing"


def test_off_lock_observation_cannot_overwrite_new_registration(tmp_path, monkeypatch):
    index = recovery.RecoveryPendingIndex(tmp_path)
    canonical = tmp_path / "input_receipts" / "original.json"
    canonical.parent.mkdir()
    canonical.write_text("{}", encoding="utf-8")
    version = index.begin("receipt", canonical.stem)
    entered, release = Event(), Event()
    original = recovery.projection_file_stamp

    def stall(path: Path):
        value = original(path)
        if path == canonical:
            entered.set()
            assert release.wait(5)
        return value

    monkeypatch.setattr(recovery, "projection_file_stamp", stall)
    with ThreadPoolExecutor(2) as pool:
        refresh = pool.submit(index.refresh, "receipt", canonical.parent)
        try:
            assert entered.wait(5)
            newer = pool.submit(index.begin, "receipt", canonical.stem).result(timeout=1)
            assert newer > version
            assert pool.submit(index.page, "receipt").result(timeout=1) == ((canonical.stem, newer),)
        finally:
            release.set()
        assert refresh.result(timeout=5) == ()
    assert not index.acknowledge("receipt", canonical.stem, version, original(canonical))
    assert index.page("receipt") == ((canonical.stem, newer),)


def _http(server, method, path, body=None):
    connection = http.client.HTTPConnection("127.0.0.1", server.server.server_port, timeout=2)
    try:
        connection.request(method, path, None if body is None else json.dumps(body), {
            "X-Gateway-Token": server._local_client_credential,
            "X-User-Id": "local-agent", "X-Channel": "chat", "Content-Type": "application/json",
        })
        response = connection.getresponse()
        return response.status, json.load(response)
    finally:
        connection.close()


def test_status_and_notices_read_published_files_during_writer_gates(gateway, monkeypatch):
    server, agent, _client = gateway
    thread = bind(agent, "wire-reader")
    row = append(agent, thread, "提交后仍可读取")
    message = agent.conversation_store.storage.message_path(thread)
    index = recovery.RecoveryPendingIndex(server.paths.root)
    index.begin("receipt", "held")
    audit = _ReadAudit(monkeypatch, agent.home_paths.root)
    with locked_json_path(message), locked_json_path(index.path), audit.observe():
        status, state = _http(server, "GET", "/status")
        assert status == 200 and "requests" in state["read_views"]
        status, notice = _http(server, "POST", "/client/notices", {
            "conversation_id": "wire-reader", "cursor_thread_id": thread, "after": 0,
        })
        assert status == 200 and notice["snapshot_ok"]
        assert notice["binding_state"] == "confirmed"
        assert [item["message_id"] for item in notice["notices"]] == [row.message_id]
        assert index.page("receipt")[0][0] == "held"


def test_input_status_keeps_read_and_write_gates_separate(gateway, monkeypatch):
    from test_pp1118_w2_receipt_diagnostics import _valid_receipt_dict

    from agent_py_agent.agent.gateway_parts.input_delivery_service import gateway_input_receipt_path
    from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic

    server, agent, _client = gateway
    request_id = "gwreq-input-wire"
    path = gateway_input_receipt_path(server.paths, request_id)
    write_json_file_atomic(path, _valid_receipt_dict(request_id), durability="state")
    audit = _ReadAudit(monkeypatch, agent.home_paths.root)
    with locked_json_path(path), audit.observe():
        status, result = _http(server, "GET", "/input-status/" + request_id)
        assert status == 200 and result["input_state"] == "consumed"
        assert result["request_id"] == request_id


def test_notice_corrupt_manifest_is_independent_of_binding_and_recovers(gateway):
    server, agent, _client = gateway
    thread = bind(agent, "wire-corruption")
    item = append(agent, thread, "原消息")
    message = agent.conversation_store.storage.message_path(thread)
    manifest = message.with_suffix(".manifest.json")
    manifest.write_bytes(b'{"corrupt":')
    request = {"conversation_id": "wire-corruption", "cursor_thread_id": thread, "after": 0}
    status, partial = _http(server, "POST", "/client/notices", request)
    assert status == 200 and partial["binding_state"] == "confirmed"
    assert partial["snapshot_ok"] is False and partial["cursor"] == 0
    assert [error["view"] for error in partial["view_errors"]] == ["messages"]
    assert partial["view_errors"][0]["effect_outcome"] == "not_started"
    manifest.unlink()
    status, recovered = _http(server, "POST", "/client/notices", request)
    assert status == 200 and recovered["snapshot_ok"] and not recovered["view_errors"]
    assert [row["message_id"] for row in recovered["notices"]] == [item.message_id]


def test_input_cursor_corruption_is_reported_without_reset(tmp_path):
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root

    paths = gateway_paths_from_root(tmp_path)
    cursor = tmp_path / "input_receipts" / "state" / "reconcile_cursor.json"
    cursor.parent.mkdir(parents=True)
    cursor.write_text('{"last_name": "../wrong.json"}', encoding="utf-8")
    original = cursor.read_bytes()
    summary = reconcile_gateway_input_receipts(paths, object())
    assert summary["checked"] == 0 and summary["errors"] == 1
    assert summary["last_error"]["reason_code"] == "INPUT_RECONCILE_CURSOR_INVALID"
    assert summary["last_error"]["field"] == "last_name"
    assert summary["last_error"]["effect"] == "not_started"
    assert cursor.read_bytes() == original
    assert not (tmp_path / "projection_state").exists()

def test_process_page_deadline_keeps_verified_prefix_and_same_generation(tmp_path, monkeypatch):
    import time

    from test_process_session_store import _running

    from agent_py_agent.agent.tooling import process_session_store as sessions
    from agent_py_agent.agent.tooling.process_scope import ProcessAccessScope

    store = sessions.ProcessSessionStore(tmp_path)
    scope = ProcessAccessScope(**_running()["access_scope"])
    for number, tag in enumerate(("third", "second", "first")):
        store.write(_running(f"bg-{tag}", started_at=number + 1.0))

    original = sessions.read_bytes_beneath
    clock = time.monotonic()
    now = clock

    def expire_after_one_read(root, parts, **options):
        nonlocal now
        value = original(root, parts, **options)
        if parts == ("bg-first.json",):
            now = clock + 1.0
        return value

    # 真实读第一页，也是末页。确定性地在成功核实首条后耗尽墙钟预算。
    with monkeypatch.context() as patch:
        patch.setattr(sessions, "time", SimpleNamespace(monotonic=lambda: now))
        patch.setattr(sessions, "read_bytes_beneath", expire_after_one_read)
        key = sessions.process_list_scope_key(_running()["access_scope"])
        page = store._read_list_page(scope, key, 10, "", clock + 1.0)

    assert [row["session_id"] for row in page.records] == ["bg-first"]
    assert page.load_errors[0]["coverage"] == "partial"
    assert page.load_errors[0]["reason"] == "deadline"
    assert page.next_cursor.endswith(":bg-first")
    resumed = store.list_page(scope, limit=10, cursor=page.next_cursor)
    assert [row["session_id"] for row in resumed.records] == ["bg-second", "bg-third"]
    assert not resumed.load_errors and not resumed.next_cursor


def test_client_session_list_reads_scoped_inflight_snapshot_under_writer(gateway, monkeypatch):
    from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic

    server, agent, _client = gateway
    session = "wire-list"
    thread = bind(agent, session)
    append(agent, thread, "已发表")
    request_id = "gwreq-list-visible"
    source = server.paths.inbox / f"{request_id}.json"
    write_json_file_atomic(source, {
        "id": request_id, "user_id": "local-agent", "status": "pending",
        "conversation": {"channel": "chat", "channel_conversation_id": session, "channel_user_id": "local-agent"},
    })
    audit = _ReadAudit(monkeypatch, agent.home_paths.root)
    with locked_json_path(source), audit.observe():
        status, result = _http(server, "POST", "/client/history", {"operation": "list", "conversation_id": session})
        assert status == 200 and result["ok"] and result["inflight_coverage"] == "complete", result
        assert any(row["thread_id"] == thread and row["active_request_id"] == request_id
                   for row in result["items"]), result


def test_count_zero_active_binding_signals_only_after_published_receipt_and_ref(tmp_path):
    from test_pp1118_w2_receipt_diagnostics import _valid_receipt_dict

    from agent_py_agent.agent.gateway_parts.input_delivery_service import (
        GatewayInputReceipt,
        bind_gateway_input_active_locked,
        read_gateway_input_receipt,
        transport_turn_input_references,
    )
    from agent_py_agent.agent.gateway_parts.io import gateway_turn_transition
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.gateway_parts.request_event_hub import subscribe_request_wake

    paths = gateway_paths_from_root(tmp_path)
    request_id, turn_id = "input-commit", "original-turn"
    receipt = GatewayInputReceipt.from_dict(_valid_receipt_dict(request_id, state="pending"))
    observed = []

    def wake():
        current = read_gateway_input_receipt(paths, request_id, snapshot_only=True)
        refs = transport_turn_input_references(paths, turn_id)
        observed.append((current.state, current.target_turn_id, tuple(ref["request_id"] for ref in refs)))

    unsubscribe = subscribe_request_wake(paths, turn_id, wake, kinds=("input",))
    try:
        with gateway_turn_transition(paths, request_id):
            updated = bind_gateway_input_active_locked(
                paths, receipt, target_turn_id=turn_id, guidance_dedupe_key=receipt.guidance_dedupe_key,
            )
        assert updated.state == "active_pending"
        assert observed == [("active_pending", turn_id, (request_id,))]
    finally:
        unsubscribe()
