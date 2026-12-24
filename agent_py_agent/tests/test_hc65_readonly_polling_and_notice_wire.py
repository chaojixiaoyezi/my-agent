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
from agent_py_agent.agent.user_space import kept_files


def test_recovery_read_cold_root_and_writer_gate(tmp_path):
    root = tmp_path / "untouched"
    index = recovery.RecoveryPendingIndex(root)
    for read in (index.page, index.caught_up, index.quarantined_count, index.quarantined_page):
        with pytest.raises(recovery.ProjectionReadUnavailableError):
            read("receipt")
    assert not root.exists()

    version = index.begin("receipt", "original")
    with ThreadPoolExecutor(1) as pool, locked_json_path(index.path):
        # WAL 读者会更新 SQLite 在共享内存中维护的读标记。
        shm_path = index.path.with_name(index.path.name + "-shm")
        modes = {p: p.stat().st_mode for p in index.path.parent.iterdir()}
        contents = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in modes if p != shm_path}
        reader = recovery.RecoveryPendingIndex(root)
        assert pool.submit(reader.page, "receipt").result(timeout=1) == (("original", version),)
        assert pool.submit(reader.caught_up, "receipt").result(timeout=1) is False
        assert {p: p.stat().st_mode for p in index.path.parent.iterdir()} == modes
        for path, expected in contents.items():
            assert (path.stat().st_mtime_ns, path.read_bytes()) == expected


@pytest.mark.parametrize("exclusive", [False, True], ids=["reserved", "exclusive"])
def test_recovery_read_retains_unavailable_rollback_state_without_writes(tmp_path, exclusive):
    index = recovery.RecoveryPendingIndex(tmp_path)
    expected = (("existing", index.begin("terminal", "existing")),)
    with index.connect() as writer:
        assert writer.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
        writer.execute("BEGIN EXCLUSIVE" if exclusive else "BEGIN IMMEDIATE")
        writer.execute("UPDATE entries SET pending=0")
        # 持 SQLite 锁期间只 stat；本进程额外打开并关闭主库 FD 会释放 POSIX 记录锁。
        def files():
            snapshot = {}
            for path in index.path.parent.iterdir():
                info = path.stat()
                snapshot[path.name] = info.st_ino, info.st_size, info.st_mtime_ns
            return snapshot

        before = files()
        if exclusive:
            with pytest.raises(recovery.ProjectionReadUnavailableError) as blocked:
                index.page("terminal")
            assert blocked.value.error_code == "PROJECTION_READ_UNAVAILABLE"
            assert blocked.value.reason == "sqlite_read_busy" and blocked.value.retryable
            assert blocked.value.effect_scope == "projection_read"
        else:
            assert index.page("terminal") == expected
        assert files() == before
        writer.rollback()
    assert index.page("terminal") == expected


def test_off_lock_observation_cannot_overwrite_new_registration(tmp_path, monkeypatch):
    with kept_files.writable_process_scope(False):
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
    with kept_files.writable_process_scope(False):
        index = recovery.RecoveryPendingIndex(server.paths.root / "legacy_recovery")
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
        with kept_files.writable_process_scope(False):
            assert index.page("receipt")[0][0] == "held"


def test_notices_keep_the_idle_upgrade_generation_while_mutating_control_revokes_it(gateway):
    from agent_py_agent.agent.user_space.storage_migration import idle_foreground_window

    server, agent, _client = gateway
    thread = bind(agent, "idle-upgrade-wire")
    row = append(agent, thread, "只读轮询")
    window = idle_foreground_window()
    assert window is not None and window()
    for _ in range(3):
        status, payload = _http(server, "POST", "/client/notices", {
            "conversation_id": "idle-upgrade-wire", "cursor_thread_id": thread, "after": 0,
        })
        assert status == 200 and payload["snapshot_ok"]
        assert [item["message_id"] for item in payload["notices"]] == [row.message_id]
        assert window()

    status, _ = _http(server, "POST", "/control", {
        "command": "/verbose on", "conversation_id": "idle-upgrade-wire",
        "metadata": {"message_id": "mutating-control-during-upgrade"},
    })
    assert status in (200, 202)
    assert not window()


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
        _turn_input_request_ids,
        bind_gateway_input_active_locked,
        read_gateway_input_receipt,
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
        summary = {"errors": 0}
        refs = _turn_input_request_ids(paths, turn_id, summary)
        assert summary["errors"] == 0
        observed.append((current.state, current.target_turn_id, refs))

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


def test_active_notices_with_approval_capability_and_held_writer_only_read(gateway, monkeypatch):
    from agent_py_agent.agent.conversation.agent_tool_approval import (
        _interactive_consumer_available,
    )
    from agent_py_agent.agent.conversation.tool_approval_scope import ToolApprovalScope
    from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic

    server, agent, _client = gateway
    session = "wire-active-root"
    store = agent.conversation_store
    thread = store.threads.get_or_create({
        "canonical_user_id": "local-agent", "channel": "chat", "channel_conversation_id": session,
        "channel_user_id": "local-agent", "owner_id": agent.home_paths.owner_id,
        "owner_home": str(agent.home_paths.owner_home_dir),
    })
    store.tasks.bind({"thread_id": thread.thread_id, "task_id": "root-task", "status": "active"})
    store.tasks.select_workspace_task({"thread_id": thread.thread_id, "task_id": "root-task"})
    request_id = "held-active-request"
    task_id = f"gateway:{request_id}"
    claim = store.claims.acquire({
        "thread_id": thread.thread_id, "task_id": task_id, "reason": "gateway_foreground_turn",
    })
    request = server.paths.processing / f"{request_id}.json"
    write_json_file_atomic(request, {
        "id": request_id, "status": "processing", "turn_phase": "open", "execution_attempt_id": "attempt-a",
        "conversation_claim": {"schema_version": "gateway_conversation_claim.v1", "request_id": request_id,
                               "thread_id": thread.thread_id, "task_id": task_id},
    })
    lease = Path(store.storage.root) / "subagent_tool_approvals" / "root-task" / ".consumer.json"
    body = {"conversation_id": session, "cursor_thread_id": thread.thread_id, "after": 0,
            "client_capabilities": {"tool_approval": True}}
    audit = _ReadAudit(monkeypatch, agent.home_paths.root)
    claim_path = store.storage.background_claim_path(thread.thread_id)
    with locked_json_path(request), locked_json_path(claim_path), audit.observe():
        status, result = _http(server, "POST", "/client/notices", body)
        assert status == 200 and result["snapshot_ok"], result
        assert result["execution_target"]["turn_id"] == request_id
        assert result["execution_target"]["claim_id"] == claim["claim_id"]
        assert result["agent_permission_requests"] == []
        assert not lease.exists()

    heartbeat = {"conversation_id": session, "action": "renew_consumer"}
    status, rejected = _http(server, "POST", "/client/agent-permission", {**heartbeat, "root_task_id": "foreign-root"})
    assert status == 400 and rejected["effect_outcome"] == "not_started"
    assert not lease.exists()
    status, result = _http(server, "POST", "/client/agent-permission", {**heartbeat, "conversation_id": "other"})
    assert status == 200 and result == {"ok": True, "state": "idle"}
    assert not lease.exists()
    status, result = _http(server, "POST", "/client/agent-permission", heartbeat)
    assert status == 200 and result == {"ok": True, "state": "renewed"}
    assert json.loads(lease.read_bytes())["root_task_id"] == "root-task"
    assert _interactive_consumer_available(agent, ToolApprovalScope(
        "worker-run", "root-task", thread.thread_id, "subagent", "worker", True,
    ))
    with audit.observe():
        assert _http(server, "POST", "/client/agent-permission", heartbeat)[0] == 200
        assert _http(server, "POST", "/client/notices", body)[0] == 200


def test_local_store_passive_tree_cold_and_live_wal_reads_do_not_create_sidecars(tmp_path):
    import sqlite3
    from contextlib import closing

    from test_local_store_control_plane import _parent_run_record

    from agent_py_agent.agent.local_storage.store import LocalStore

    path = tmp_path / "local" / "local.db"
    store = LocalStore(path)
    record = _parent_run_record()
    store.upsert_agent_run(record)
    wal = path.with_name(path.name + "-wal")
    shm = path.with_name(path.name + "-shm")
    # 显式构造已平稳停写的冷库。LocalStore 的原生短连接特意保留 WAL，让后台负责检查点。
    with closing(sqlite3.connect(path)) as checkpoint:
        assert tuple(checkpoint.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()) == (0, 0, 0)
    assert path.read_bytes()[18:20] == b"\x02\x02"
    assert not wal.exists() and not shm.exists()
    assert [row.run_id for row in store.list_agent_tree(record.root_task_id).runs] == [record.run_id]
    assert not wal.exists() and not shm.exists()

    cold_bytes = path.read_bytes()
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("UPDATE legacy_agent_runs SET latest_summary='published'")
        writer.commit()
        committed_wal = wal.read_bytes()
        assert committed_wal and shm.exists()
        writer.execute("UPDATE legacy_agent_runs SET latest_summary='uncommitted'")
        assert store.list_agent_tree(record.root_task_id).runs[0].latest_summary == "published"
        writer.rollback()
    # 真实提交后的 WAL 仍可能留下，但 SHM 因崩溃或删除缺失。读取应保守返回未知，不创建共享侧车。
    path.write_bytes(cold_bytes)
    wal.write_bytes(committed_wal)
    assert not shm.exists()
    with pytest.raises(recovery.ProjectionReadUnavailableError):
        store.list_agent_tree(record.root_task_id)
    assert not shm.exists()
    assert wal.read_bytes() == committed_wal


def test_recovery_directory_page_uses_shared_native_cursor(tmp_path):
    from agent_py_agent.agent.io.bounded_directory import directory_page

    assert recovery.directory_page is directory_page
    expected = {f"legacy-{index}.json" for index in range(170)}
    for name in expected:
        (tmp_path / name).touch()
    visited, cursor = set(), ""
    for _ in range(4):
        names, cursor, complete = recovery.directory_page(tmp_path, cursor)
        assert len(names) <= 128 and not visited.intersection(names)
        visited.update(names)
        if complete:
            break
    assert complete and visited == expected


@pytest.mark.parametrize("stage", ["discovery", "quarantine_count"])
def test_reconcile_defers_projection_contention_without_hiding_corruption(tmp_path, monkeypatch, stage):
    from test_gateway_input_delivery import _receipts

    from agent_py_agent.agent.gateway_parts import input_delivery_service as delivery

    paths = _receipts(tmp_path, ["queued"])
    index = recovery.RecoveryPendingIndex(paths.root)
    if stage == "discovery":
        target, method = delivery, "_reconcile_receipt_paths"
    else:
        target, method = recovery.RecoveryPendingIndex, "quarantined_count"

    for retryable in (True, False):
        reason = "projection_generation_changed" if retryable else "projection_path_unverified"
        unavailable = recovery.ProjectionReadUnavailableError(reason)
        unavailable.reason = reason
        unavailable.effect_scope = "projection_read"
        unavailable.retryable = retryable

        def fail(*args, **kwargs):
            raise unavailable

        monkeypatch.setattr(target, method, fail)
        summary = delivery.reconcile_gateway_input_receipts(paths, object())
        if retryable:
            assert summary["deferred_busy"] == 1
            assert summary["last_deferred"]["stage"] == stage
            assert summary["last_deferred"]["reason"] == reason
            delivery.raise_if_input_reconcile_unsettled(summary)
        else:
            assert summary["deferred_busy"] == 0
            assert summary["last_error"]["reason"] == reason
            with pytest.raises(delivery.GatewayInputReconcileUnsettledError, match=reason):
                delivery.raise_if_input_reconcile_unsettled(summary)
    assert index.page("receipt")[0][0] == "receipt-000"


def test_cold_receipt_reconcile_can_overlap_terminal_projection_birth(tmp_path):
    from agent_py_agent.agent.gateway_parts import input_delivery_service as delivery
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root

    with kept_files.writable_process_scope(False):
        paths = gateway_paths_from_root(tmp_path)
        index = recovery.RecoveryPendingIndex(paths.root)
        with ThreadPoolExecutor(1) as pool, recovery.private_projection_connection(index.path) as db:
            assert index.path.is_file()
            assert db.execute("PRAGMA user_version").fetchone() == (0,)
            assert not (paths.root / "input_receipts").exists()
            summary = pool.submit(reconcile_gateway_input_receipts, paths, object()).result(timeout=5)
            delivery.raise_if_input_reconcile_unsettled(summary)
            assert summary["checked"] == summary["quarantined"] == summary["deferred_busy"] == 0
            assert not summary["yielded"]
            assert db.execute("PRAGMA user_version").fetchone() == (0,)

        terminal = index.begin("terminal", "first-terminal")
        assert index.page("terminal") == (("first-terminal", terminal),)
        receipt_dir = paths.root / "input_receipts"
        receipt_dir.mkdir()
        receipt = receipt_dir / "bad-receipt.json"
        receipt.write_text("{}", encoding="utf-8")
        index.refresh("receipt", receipt_dir)
        ((key, version),) = index.page("receipt")
        assert index.quarantine("receipt", key, version, recovery.projection_file_stamp(receipt))
        settled = reconcile_gateway_input_receipts(paths, object())
        delivery.raise_if_input_reconcile_unsettled(settled)
        assert settled["quarantined"] == 1
        assert index.quarantined_page("receipt") == ((key, version),)
