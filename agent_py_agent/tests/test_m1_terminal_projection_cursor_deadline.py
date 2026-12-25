"""限时投影读与代次门共用同一截止时间；终态确认和重启仍以持久索引为准。"""
from __future__ import annotations

import json
import time
from collections import OrderedDict
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.gateway_parts import io, recovery
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import claim_request, ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex
from agent_py_agent.agent.io.readonly_sqlite import ProjectionReadUnavailableError
from agent_py_agent.agent.runtime_db.recovery_guard import runtime_db_generation_guard
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.kept_helpers import kept_bytes


def _cursor_payload(paths, cursor):
    if kept_files.is_enabled(paths.root, scope="gateway"):
        return dict(recovery._KEPT_TERMINAL_CURSORS.get(cursor, {}))
    return io.read_json_snapshot(cursor).payload


def _existing_generation(index):
    # 新投影库不要求侧车。用原代次门建立已有侧车的库，不让读者创建它。
    with runtime_db_generation_guard(index.path):
        pass
    return json_io.path_thread_lock(index.path.with_name(index.path.name + ".generation.lock"))


def _observe_mutex(patch, handle, clock, deadline, *, busy):
    mutex = handle.lock
    waits = []

    def acquire(*, timeout=None):
        # 旧实现不传 timeout，应立即报错而非在本线程阻塞。
        waits.append(timeout)
        assert timeout == pytest.approx(deadline - clock[0])
        acquired = mutex.acquire(timeout=timeout)
        assert acquired is not busy
        clock[0] = deadline
        return acquired

    patch.setattr(handle, "lock", SimpleNamespace(acquire=acquire, release=mutex.release))
    return waits


@pytest.mark.parametrize("phase", ["before", "waiting", "acquired"])
def test_terminal_work_state_expires_at_generation_mutex(tmp_path, monkeypatch, phase):
    index = RecoveryPendingIndex(tmp_path)
    with index.connect():
        pass
    handle = _existing_generation(index)
    mutex = handle.lock
    clock = [time.monotonic()]
    deadline = clock[0] + 0.125
    reader = RecoveryPendingIndex(tmp_path, blocking=False, deadline=deadline)
    original = json_io.path_thread_lock
    verified = []
    matches = json_io._descriptor_matches_lock_path

    def arrive(path):
        result = original(path)
        if result is handle:
            clock[0] = deadline if phase == "before" else deadline - 0.015625
        return result

    def observe(fd, path, **kwargs):
        if path.name == index.path.name + ".generation.lock":
            verified.append(path)
        return matches(fd, path, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(time, "monotonic", lambda: clock[0])
        patch.setattr(json_io, "path_thread_lock", arrive)
        patch.setattr(json_io, "_descriptor_matches_lock_path", observe)
        waits = _observe_mutex(patch, handle, clock, deadline, busy=phase == "waiting")
        if phase == "waiting":
            mutex.acquire()
        try:
            with pytest.raises(ProjectionReadUnavailableError) as failure:
                reader.terminal_work_state()
            assert mutex.locked() is (phase == "waiting")
        finally:
            if phase == "waiting":
                mutex.release()
    assert waits == ([] if phase == "before" else [0.015625])
    assert not verified
    error = failure.value
    assert (error.reason, error.retryable, error.operation, error.effect_outcome) == (
        "projection_read_deadline", True, "open", "not_started",
    )
    assert index.terminal_work_state() == (True, 0)


def test_unbounded_reads_retain_generation_contract(tmp_path, monkeypatch):
    index = RecoveryPendingIndex(tmp_path)
    with index.connect():
        pass
    marker = index.path.with_name(index.path.name + ".generation.lock")
    # 写方初始化代次门，限时读既不替换它，也不替缺代次门的旧库创建它。
    original = marker.stat()
    assert RecoveryPendingIndex(tmp_path, blocking=False, deadline=time.monotonic() + 5).terminal_work_state() == (True, 0)
    assert marker.stat() == original
    marker.unlink()
    assert RecoveryPendingIndex(tmp_path, blocking=False, deadline=time.monotonic() + 5).terminal_work_state() == (True, 0)
    assert not marker.exists()
    handle = _existing_generation(index)
    mutex = handle.lock
    calls = []

    def acquire(*args, **kwargs):
        calls.append((args, kwargs))
        return mutex.acquire(*args, **kwargs)

    monkeypatch.setattr(handle, "lock", SimpleNamespace(acquire=acquire, release=mutex.release))
    assert index.terminal_work_state() == (True, 0)
    assert calls == [((), {})] and not mutex.locked()


@pytest.mark.parametrize("owner", ["local/main", "providers/feishu/users/fixture"])
def test_cursor_timeout_keeps_successor_and_one_reply_across_restart(tmp_path, monkeypatch, owner):
    with kept_files.writable_process_scope(False):
        _run_cursor_timeout_keeps_successor_and_one_reply_across_restart(tmp_path, monkeypatch, owner)


def _run_cursor_timeout_keeps_successor_and_one_reply_across_restart(tmp_path, monkeypatch, owner):
    from agent_py_agent.agent.gateway_parts import gateway_history_index

    monkeypatch.setattr(gateway_history_index, "_EXPORT_GROUP_ROWS", 1)
    paths = gateway_paths_from_root(tmp_path / owner / "gateway")
    ensure_gateway_folders(paths)
    channel = "local" if owner == "local/main" else "feishu"
    keys = ("a-first", "b-next")
    evidence = {}
    for key in keys:
        request = io.write_gateway_request(paths, {
            "id": key, "kind": "ask", "prompt": "合成回执", "metadata": {"channel": channel},
        })
        claim = claim_request(paths, request)
        assert claim is not None
        canonical = recovery.terminalize_gateway_request_file(
            paths, claim.path, paths.done, key, terminal_response={"id": key, "ok": True, "status": "done"},
            expected_execution_attempt_id=claim.execution_attempt_id, expected_lease_epoch=claim.lease_epoch,
        )
        recovery._project_recovered_terminal_response(paths, key, True)
        for file in (canonical, paths.responses / canonical.name):
            evidence[file] = kept_bytes(file)

    index = RecoveryPendingIndex(paths.root)
    index.refresh("terminal", paths.terminal, force=True)
    first, second = index.page("terminal")
    assert (first[0], second[0]) == keys
    handle = _existing_generation(index)
    clock = [time.monotonic()]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    work_state = RecoveryPendingIndex.terminal_work_state
    waits = []

    def busy_cursor(current):
        with handle.lock, monkeypatch.context() as patch:
            clock[0] = current.deadline - 0.015625
            waits.append(_observe_mutex(patch, handle, clock, current.deadline, busy=True))
            return work_state(current)

    cursor = paths.root / "projection_state" / "terminal_cursor.json"
    page = {}
    with monkeypatch.context() as patch:
        patch.setattr(RecoveryPendingIndex, "terminal_work_state", busy_cursor)
        assert recovery.repair_gateway_terminal_projections(
            paths, agent=None, limit=1, slice_ms=125, page_report=page,
        ) == (0, [])
    assert waits == [[0.015625]]
    assert page["budget_exhausted"] and page["scan_pending"] and not page["cursor_contended"]
    saved = _cursor_payload(paths, cursor)
    assert saved["last_name"] == "a-first.json" and not saved["caught_up"] and saved["settlement_pending"]
    assert index.page("terminal") == (second,)

    # 丢弃访问位置，重开索引；重复启动复核不得重投或生成第二份历史。
    monkeypatch.setattr(recovery, "_TERMINAL_VISIT_PROGRESS", OrderedDict())
    for expected_rows in (1, 0):
        resume = {}
        assert recovery.repair_gateway_terminal_projections(
            paths, agent=None, limit=1, slice_ms=125, full_scan=True, page_report=resume,
        ) == (0, [])
        assert resume["selected"] == expected_rows and resume["scan_pending"]
        assert RecoveryPendingIndex(paths.root).page("terminal") == ()
        # 全扫首块含目录项，下一次原生空读才是 EOF。仅清空待核行不能宣告追平。
        scanning = _cursor_payload(paths, cursor)
        assert not scanning["caught_up"] and scanning["settlement_pending"]
        if expected_rows:
            assert scanning["last_name"] == "b-next.json"
        eof = {}
        assert recovery.repair_gateway_terminal_projections(
            paths, agent=None, limit=1, slice_ms=125, page_report=eof,
        ) == (0, [])
        assert eof["selected"] == 0 and not eof["scan_pending"]
        complete = _cursor_payload(paths, cursor)
        assert complete["caught_up"] and not complete["settlement_pending"]
    assert [json.loads(line)["id"] for line in paths.history.read_bytes().splitlines()] == list(keys)
    assert not list(paths.inbox.glob("*.json")) and not list(paths.processing.glob("*.json"))
    assert all(kept_bytes(file) == data for file, data in evidence.items())
