"""一次停放旧的未证投影；后续请求、游标与原件版本各自前进。"""
from __future__ import annotations

import os
import time
from collections import OrderedDict
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import io, recovery
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex
from agent_py_agent.agent.gateway_parts.request_owner_binding import bind_request_owner
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space import kept_files


@pytest.fixture(autouse=True)
def _legacy_disk_layout():
    with kept_files.writable_process_scope(False):
        yield


@pytest.fixture(params=["local", "feishu"])
def lane(tmp_path, request):
    channel = request.param
    owner = "local/main" if channel == "local" else "providers/feishu/users/ou_fixture"
    paths = gateway_paths_from_root(tmp_path / "owners" / owner / "workspace/runtime/services/gateway")
    ensure_gateway_folders(paths)
    host = SimpleNamespace(home_paths=SimpleNamespace(root=tmp_path),
                           config=AgentConfig(gateway_per_user_owner_scoping=True))

    def put(key, *, age=0, needs_store=False):
        request_row = bind_request_owner(host, {
            "id": key, "kind": "ask", "prompt": key, "save": False,
            "user_id": "local-agent" if channel == "local" else "ou_fixture",
            "metadata": {"channel": channel, "channel_chat_type": "p2p", "channel_chat_id": "fixture"},
        })
        assert request_row["owner_id"] == owner
        if needs_store:
            request_row["conversation_claim"] = {
                "schema_version": "gateway_conversation_claim.v1", "request_id": key,
                "task_id": f"gateway:{key}", "thread_id": f"thread-{key}",
            }
        response = {"id": key, "ok": True, "status": "done", "response": key, "ended_at": time.time() - age}
        row = recovery._terminal_gateway_request_payload(key, request_row, response)
        path = paths.terminal / f"{key}.json"
        io.write_json_file_atomic(path, row)
        if age:
            os.utime(path, (response["ended_at"],) * 2)
        io.write_json_file_atomic(paths.done / path.name, row)
        return path

    return paths, put, RecoveryPendingIndex(paths.root), paths.root / "projection_state/terminal_cursor.json"


def _step(paths, limit=16):
    return _visit(paths, limit, {})


def _visit(paths, limit, page):
    return recovery.repair_gateway_terminal_projections(paths, agent=None, slice_ms=5000, limit=limit, page_report=page)


def _drain(paths, cursor):
    errors = []
    for _ in range(12):
        page = {}
        errors.extend(_visit(paths, 1, page)[1])
        saved = io.read_json_snapshot(cursor).payload
        # 游标忙时盘上仍是上一轮的完成状态，须同时核对本轮回执。
        if saved.get("caught_up") and not page["scan_pending"]:
            break
    assert not page["scan_pending"], page
    assert saved["caught_up"] and not saved["settlement_pending"], saved
    return errors


def test_old_unproven_version_exits_page_and_new_request_settles_on_first_tick(lane, monkeypatch):
    paths, put, index, cursor = lane
    first = put("a-good")
    old = put("b-old", age=8 * 86400, needs_store=True)
    last = put("c-good")
    original = old.read_bytes()
    [held] = _drain(paths, cursor)
    assert held["quarantined"] and held["error_code"] == "GATEWAY_OLD_TERMINAL_PROJECTION_UNPROVEN"
    assert held["effect_outcome"] == "not_started"
    assert io.read_json_snapshot(cursor).payload["quarantined"] == 1
    assert not index.page("terminal")
    [(key, version)] = index.quarantined_page("terminal")
    assert key == old.stem and not (paths.responses / old.name).exists()
    assert all(recovery._terminal_projection_marker_matches(paths, item) for item in (first, last))

    def observe(reader):
        def checked(path, **kwargs):
            assert path not in {old, recovery._terminal_projection_marker_path(paths, old.stem)}
            return reader(path, **kwargs)
        return checked

    monkeypatch.setattr(recovery, "read_json_snapshot", observe(recovery.read_json_snapshot))
    monkeypatch.setattr(recovery, "read_json_file_report", observe(recovery.read_json_file_report))
    monkeypatch.setattr(recovery, "_TERMINAL_VISIT_PROGRESS", OrderedDict())
    saved = cursor.stat()
    for _ in range(6):
        assert _step(paths) == (0, [])
        assert os.path.samestat(cursor.stat(), saved)
    new = put("a-new")
    assert _step(paths, 1) == (1, [])
    assert io.read_json_snapshot(paths.responses / new.name).payload["response"] == new.stem
    assert index.quarantined_page("terminal") == ((key, version),)
    assert old.read_bytes() == original


def test_republished_canonical_wakes_only_its_own_held_version(lane):
    paths, put, index, cursor = lane
    old = put("original", age=9 * 86400)
    assert len(_drain(paths, cursor)) == 1
    [(key, version)] = index.quarantined_page("terminal")
    io.write_json_file_atomic(old, io.read_json_snapshot(old).payload)
    [(new_key, new_version)] = index.page("terminal")
    assert new_key == key and new_version > version and not index.quarantined_page("terminal")
    assert _step(paths) == (1, [])
    assert recovery._terminal_projection_marker_matches(paths, old)
    assert not _drain(paths, cursor)
    assert io.read_json_snapshot(cursor).payload["quarantined"] == 0


def test_hourly_discovery_can_observe_late_completion_without_rebuilding_old_answer(lane, monkeypatch):
    from agent_py_agent.agent.gateway_parts import gateway_history_index

    monkeypatch.setattr(gateway_history_index, "_EXPORT_GROUP_ROWS", 1)
    paths, put, index, cursor = lane
    old = put("late", age=8 * 86400)
    assert len(_drain(paths, cursor)) == 1
    recovery._project_recovered_terminal_response(paths, old.stem, True)
    assert _step(paths) == (0, []) and index.quarantined_count("terminal") == 1
    later = time.time() + 3700
    monkeypatch.setattr(time, "time", lambda: later)
    write_cursor = recovery._write_terminal_projection_cursor
    deferred = []

    def busy_once(path, state, *, blocking, step):
        if not deferred:
            deferred.append(state.quarantined)
            raise BlockingIOError("游标本轮未写入")
        return write_cursor(path, state, blocking=blocking, step=step)

    monkeypatch.setattr(recovery, "_write_terminal_projection_cursor", busy_once)
    assert not _drain(paths, cursor)
    assert deferred == [0]
    assert not index.quarantined_page("terminal")
    assert io.read_json_snapshot(cursor).payload["quarantined"] == 0
    assert len(paths.history.read_bytes().splitlines()) == 1


def test_caught_up_without_changes_writes_nothing_even_after_nonempty_page(lane):
    paths, put, index, cursor = lane
    put("ready", age=6 * 86400)
    for _ in range(3):
        index.refresh("terminal", paths.terminal)
    assert _step(paths) == (1, [])
    assert not _drain(paths, cursor)
    put("just-arrived")
    assert _step(paths) == (1, [])
    assert io.read_json_snapshot(cursor).payload["caught_up"]
    before = cursor.stat()
    for _ in range(5):
        assert _step(paths) == (0, [])
        assert os.path.samestat(before, cursor.stat())


def test_no_progress_rotation_is_paced_and_pending_survives_restart(lane, monkeypatch):
    paths, put, index, cursor = lane
    rows = [put(key, needs_store=True) for key in ("a", "b", "c")]
    for _ in range(3):
        index.refresh("terminal", paths.terminal)
    pending = index.page("terminal")
    now = [time.time()]
    monkeypatch.setattr(time, "time", lambda: now[0])
    clock = [time.monotonic()]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    picked = []
    settle = recovery._settle_committed_terminal

    def counted(owner_paths, path, *args):
        picked.append(path)
        return settle(owner_paths, path, *args)

    monkeypatch.setattr(recovery, "_settle_committed_terminal", counted)
    for _ in range(2):
        _step(paths, 1)
    snapshot = cursor.stat()
    for _ in range(6):
        now[0] += 5
        clock[0] += 5
        os.utime(paths.terminal, None)  # 正常侧车增删会改变目录戳，但不代表任何一笔已结。
        _step(paths, 1)
        assert os.path.samestat(snapshot, cursor.stat())
    assert picked[-6:] == rows[2:] + rows + rows[:2]
    assert index.page("terminal") == pending and not index.quarantined_page("terminal")
    now[0] += 31
    clock[0] += 31
    _step(paths, 1)
    assert not os.path.samestat(snapshot, cursor.stat())
    monkeypatch.setattr(recovery, "_TERMINAL_VISIT_PROGRESS", OrderedDict())
    monkeypatch.setattr(recovery, "_TERMINAL_RETRY", OrderedDict())
    for _ in rows:
        _step(paths, 1)
    assert picked[-3:] == rows
    assert RecoveryPendingIndex(paths.root).page("terminal") == pending


@pytest.mark.parametrize("unavailable", ["cold", "unreadable"])
def test_missing_evidence_parks_old_without_writing_a_hot_answer_or_discarding_fresh(lane, monkeypatch, unavailable):
    paths, put, index, cursor = lane
    old = put("a-late", age=8 * 86400)
    recent = put("b-recent")
    rows = (old, recent)
    if unavailable == "cold":
        def missing(_paths, path):
            raise recovery._TerminalStampUnavailable(path)
        monkeypatch.setattr(recovery, "_terminal_projection_settled", missing)
    else:
        read = recovery.read_json_snapshot

        def missing(path, **kwargs):
            if path in rows:
                return io.GatewayJsonReadReport({}, {"error_type": "OSError"})
            return read(path, **kwargs)
        monkeypatch.setattr(recovery, "read_json_snapshot", missing)
    projected, errors = _step(paths)
    assert not projected and not any((paths.responses / item.name).exists() for item in rows)
    assert errors[0]["error_code"] == "GATEWAY_OLD_TERMINAL_PROJECTION_UNPROVEN"
    assert [key for key, _ in index.quarantined_page("terminal")] == [old.stem]
    assert [key for key, _ in index.page("terminal")] == [recent.stem]
    assert io.read_json_snapshot(cursor).payload["settlement_pending"]


def test_held_version_cas_loses_to_a_new_registration(lane, monkeypatch):
    paths, put, index, cursor = lane
    old = put("replace", age=8 * 86400)
    quarantine = RecoveryPendingIndex.quarantine

    def register_before_cas(current, kind, key, version, stamp):
        assert key == old.stem and index.begin(kind, key) > version
        return quarantine(current, kind, key, version, stamp)

    with monkeypatch.context() as patch:
        patch.setattr(RecoveryPendingIndex, "quarantine", register_before_cas)
        count, errors = _step(paths)
        assert not count and errors[0]["quarantined"] is False
    assert not index.quarantined_page("terminal") and index.page("terminal")
    assert io.read_json_snapshot(cursor).payload["settlement_pending"]
    io.write_json_file_atomic(old, io.read_json_snapshot(old).payload)
    assert _step(paths) == (1, [])
    assert recovery._terminal_projection_marker_matches(paths, old)
