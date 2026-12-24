"""B5A-S1：会话判空在重排队、索引重建、暂时性读错误与目录不可读时都不报假空闲；截断与延期清理会唤醒后台。"""
from __future__ import annotations

import errno
import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import (
    control_service,
    recovery_pending_index,
    request_active_index,
    request_ready_index,
)
from agent_py_agent.agent.gateway_parts import io as gateway_io
from agent_py_agent.agent.gateway_parts.control_service import (
    GatewayControlScope,
    build_gateway_status_snapshot,
)
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.recovery_pending_index import private_projection_connection
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity


@pytest.fixture(autouse=True)
def _legacy_file_mode():
    with kept_files.writable_process_scope(False):
        yield

# 线程交错等待上限（秒）：只作防挂死的兜底，正常路径靠事件推进。
_INTERLEAVE_WAIT_SECONDS = 20.0


def _record(request_id, actor, *, status):
    return {"id": request_id, "kind": "ask", "status": status, "user_id": actor, "prompt": request_id,
            "conversation": {"channel": "feishu", "channel_conversation_id": "session",
                             "canonical_user_id": actor, "channel_user_id": actor}}


@pytest.fixture
def spool(tmp_path, monkeypatch):
    paths = gateway_paths_from_root(tmp_path / "spool")
    for folder in (paths.inbox, paths.processing, paths.terminal):
        folder.mkdir(parents=True, exist_ok=True)
    wakes = []
    monkeypatch.setattr(request_active_index, "wake_active_index", wakes.append)
    monkeypatch.setattr(request_ready_index, "wake_active_index", wakes.append)
    return paths, wakes, tmp_path


def _snapshot(paths, root, actor="alice"):
    return build_gateway_status_snapshot(paths, GatewayControlScope(actor, "feishu", "session"), AgentConfig(),
                                         root / "cold-home", OwnerIdentity.provider_user("feishu", actor))


def _state(result):
    return result.get("task_status", {}).get("state")


def _drain(paths):
    for _step in range(1000):
        if not request_active_index.reconcile_active_slice(paths.inbox, wait=True):
            return
    raise AssertionError("活动索引重建没有收敛")


def _database(paths):
    return paths.root / "request-ready.sqlite3"


def _rows(paths, sql, args=()):
    connection = sqlite3.connect(_database(paths))
    try:
        return connection.execute(sql, args).fetchall()
    finally:
        connection.close()


def _execute(paths, sql, args=()):
    connection = sqlite3.connect(_database(paths))
    try:
        connection.execute(sql, args)
        connection.commit()
    finally:
        connection.close()


@contextmanager
def _busy_registration(*_args, **_kwargs):
    raise BlockingIOError(errno.EAGAIN, "fixture: projection lock busy")
    yield  # pragma: no cover - 只为构成生成器


def _deferred_requeue(monkeypatch, source, target, payload):
    """重排队搬运撞上投影写锁：登记失败，rename 照常进行（原 S4-5d 语义）。"""
    with monkeypatch.context() as patch:
        patch.setattr(request_ready_index, "pending_ready_change", _busy_registration)
        request_ready_index.move_pending_request(source, target, payload)


def _straddle_stamp(monkeypatch, module, trigger, action):
    """第一次探测 trigger 时先执行 action（夹在两次探测之间的搬运），再返回真实探测结果。"""
    real = recovery_pending_index.projection_file_stamp
    fired = []

    def stamp(path):
        if path == trigger and not fired:
            fired.append(path)
            action()
        return real(path)

    monkeypatch.setattr(module, "projection_file_stamp", stamp)
    return fired


def _running_request(paths, name="mine"):
    payload = _record(name, "alice", status="processing")
    write_json_file_atomic(paths.processing / f"{name}.json", payload)
    return payload, paths.processing / f"{name}.json", paths.inbox / f"{name}.json"


def _requeue_payload(payload, source):
    """像真实重排队那样：先在 processing 原地改回 pending 正文，再搬回待派发目录。"""
    requeued = dict(payload, status="pending")
    write_json_file_atomic(source, requeued)
    return requeued


def test_requeue_with_a_deferred_registration_between_the_lookups_is_never_idle(spool, monkeypatch):
    paths, _wakes, root = spool
    _drain(paths)
    payload, source, target = _running_request(paths)
    requeued = _requeue_payload(payload, source)
    assert _state(_snapshot(paths, root)[0]) == "running"
    fired = _straddle_stamp(monkeypatch, control_service, source,
                            lambda: _deferred_requeue(monkeypatch, source, target, requeued))
    result, _coverage = _snapshot(paths, root)
    assert fired and target.is_file() and not source.exists()
    assert result["ok"] is True and _state(result) == "queued", result


def test_requeue_whose_intent_the_lane_already_applied_is_never_idle(spool, monkeypatch):
    paths, _wakes, root = spool
    _drain(paths)
    payload, source, target = _running_request(paths)
    requeued = _requeue_payload(payload, source)
    with request_ready_index.pending_ready_change(target, requeued, blocking=False):
        # 写者已登记意图、尚未 rename；后台此时把意图转成成员并追平已应用前沿。
        request_active_index.reconcile_active_slice(paths.inbox, wait=True)
        assert _rows(paths, "SELECT name FROM active_intents") == []
        fired = _straddle_stamp(monkeypatch, control_service, source, lambda: source.replace(target))
        result, _coverage = _snapshot(paths, root)
    assert fired and target.is_file()
    assert result["ok"] is True and _state(result) == "queued", result


def test_cleanup_never_forgets_a_request_moved_back_between_its_lookups(spool, monkeypatch):
    paths, _wakes, root = spool
    _drain(paths)
    payload, source, target = _running_request(paths)
    _execute(paths, "UPDATE active_members SET added_at=0 WHERE name='mine.json'")  # 早已超过孤儿时限
    requeued = _requeue_payload(payload, source)
    fired = _straddle_stamp(monkeypatch, request_active_index, source,
                            lambda: _deferred_requeue(monkeypatch, source, target, requeued))
    request_active_index.forget_finished_active_request(paths.inbox, "mine.json")
    assert fired and target.is_file()
    assert _rows(paths, "SELECT name FROM active_members WHERE name='mine.json'") == [("mine.json",)]
    monkeypatch.setattr(request_active_index, "projection_file_stamp", recovery_pending_index.projection_file_stamp)
    result, _coverage = _snapshot(paths, root)
    assert result["ok"] is True and _state(result) == "queued", result


def test_truncated_shard_wakes_cleanup_and_recovers(spool):
    paths, wakes, root = spool
    _drain(paths)
    shard = request_active_index.active_request_shard(_record("x", "alice", status="pending"))
    finished = [f"done-{index:03d}.json" for index in range(control_service._STATUS_VIEW_MAX_QUEUE_ENTRIES + 1)]
    connection = sqlite3.connect(_database(paths))
    try:
        connection.executemany("INSERT INTO active_members VALUES(?,?,0)", [(name, shard) for name in finished])
        connection.commit()
    finally:
        connection.close()
    for name in finished:  # 已有终态、热文件已删，但没人把它们移出成员（清理延期或漏挂钩）。
        (paths.terminal / name).write_text(json.dumps({"id": name[:-5], "status": "completed"}))
    wakes.clear()
    result, coverage = _snapshot(paths, root)
    assert coverage == "unknown" and result["coverage_gaps"] == ["STATUS_ACTIVE_INDEX_SHARD_TRUNCATED"], result
    assert wakes == [paths.inbox]
    _drain(paths)  # 被唤醒的后台清理
    result, _coverage = _snapshot(paths, root)
    assert result["ok"] is True and _state(result) == "idle", result


def test_cleanup_deferred_by_a_busy_index_wakes_the_lane(spool, monkeypatch):
    paths, wakes, _root = spool
    _drain(paths)
    _payload, source, _target = _running_request(paths)
    (paths.terminal / "mine.json").write_text(json.dumps({"id": "mine", "status": "completed"}))
    source.unlink()
    wakes.clear()
    monkeypatch.setattr(request_active_index, "private_projection_connection", _busy_registration)
    request_active_index.forget_finished_active_request(paths.inbox, "mine.json")
    assert wakes == [paths.inbox]


def test_writer_from_before_a_rebuild_never_deletes_a_new_intent(spool):
    paths, _wakes, _root = spool
    _drain(paths)
    old, new = _record("old", "alice", status="pending"), _record("new", "alice", status="pending")
    with private_projection_connection(_database(paths)) as db:
        old_ticket = request_active_index.register_active_intent(db, paths.inbox / "old.json", old)
    _execute(paths, "DROP TABLE active_intents")  # 索引被重建：旧意图随旧表消失
    with private_projection_connection(_database(paths)) as db:
        new_ticket = request_active_index.register_active_intent(db, paths.inbox / "new.json", new)
    assert tuple(new_ticket[:2]) == tuple(old_ticket[:2])  # 新表里同分片同序号
    with private_projection_connection(_database(paths)) as db:
        request_active_index.resolve_active_intent(db, paths.inbox / "old.json", old_ticket, old)
    assert _rows(paths, "SELECT name FROM active_intents") == [("new.json",)]


def test_frontier_reread_tells_a_rebuilt_index_with_equal_counts_apart(spool):
    paths, _wakes, _root = spool
    _drain(paths)
    write_json_file_atomic(paths.inbox / "mine.json", _record("mine", "alice", status="pending"))
    scope = GatewayControlScope("alice", "feishu", "session")
    shards = request_active_index.status_scope_shards(scope)
    before = request_active_index.read_active_frontiers(paths.inbox, shards)
    committed = dict(_rows(paths, "SELECT shard, committed FROM active_frontiers"))
    for suffix in ("", "-journal", "-wal", "-shm"):
        (paths.root / f"request-ready.sqlite3{suffix}").unlink(missing_ok=True)
    _drain(paths)
    for shard, value in committed.items():  # 重建后的前沿数值碰巧与重建前相同
        _execute(paths, "INSERT INTO active_frontiers VALUES(?,?,?) ON CONFLICT(shard) DO UPDATE "
                        "SET committed=excluded.committed, applied=excluded.applied", (shard, value, value))
    after = request_active_index.read_active_frontiers(paths.inbox, shards)
    assert before is not None and after is not None and after != before


# 写者失败只留下意图，不在失败路径起后台线程（它会与就绪索引修复抢同一把投影锁）；读者撞上前沿缺口给“未知”并唤醒后台，
#   转换后再读得到真相。
def test_failed_canonical_write_reads_unknown_and_the_reader_wakes_the_lane(spool):
    paths, wakes, root = spool
    _drain(paths)
    wakes.clear()
    with pytest.raises(OSError, match="fixture"):
        with request_ready_index.pending_ready_change(paths.inbox / "a.json", _record("a", "alice", status="pending")):
            raise OSError("fixture: canonical pending write failed")
    with pytest.raises(OSError, match="fixture"):
        with request_active_index.processing_active_change(paths.processing / "b.json",
                                                           _record("b", "alice", status="processing")):
            raise OSError("fixture: canonical processing write failed")
    assert wakes == []
    result, coverage = _snapshot(paths, root)
    assert coverage == "unknown" and result["coverage_gaps"] == ["STATUS_ACTIVE_INDEX_FRONTIER_GAP"], result
    assert wakes == [paths.inbox]
    _drain(paths)
    result, _coverage = _snapshot(paths, root)
    assert result["ok"] is True and _state(result) == "idle", result


@pytest.mark.parametrize("code", [errno.EIO, errno.EMFILE])
def test_transient_read_failure_in_the_startup_pass_is_retried_not_hidden(spool, monkeypatch, code):
    paths, _wakes, root = spool
    # 启动前已在途、未登记的 processing 原件（直接落盘，由启动核对收编）。
    (paths.processing / "mine.json").write_text(json.dumps(_record("mine", "alice", status="processing")))
    real = gateway_io.read_bytes_beneath
    failed = []

    def flaky(root_, parts, *args, **kwargs):
        if parts and parts[-1] == "mine.json" and not failed:
            failed.append(parts)
            raise OSError(code, "fixture: transient read failure")
        return real(root_, parts, *args, **kwargs)

    monkeypatch.setattr(gateway_io, "read_bytes_beneath", flaky)
    _drain(paths)
    assert failed
    result, _coverage = _snapshot(paths, root)
    assert result["ok"] is True and _state(result) == "running" and result["request_id"] == "mine", result


def test_corrupt_record_in_the_startup_pass_does_not_block_coverage(spool):
    paths, _wakes, root = spool
    (paths.processing / "junk.json").write_text("{not json")
    (paths.processing / "mine.json").write_text(json.dumps(_record("mine", "alice", status="processing")))
    _drain(paths)
    result, _coverage = _snapshot(paths, root)
    assert result["ok"] is True and _state(result) == "running" and result["request_id"] == "mine", result


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="需要非 root 才能制造权限拒绝")
def test_unreadable_spool_directory_is_unknown_never_idle(spool):
    paths, _wakes, root = spool
    _drain(paths)
    requests = paths.inbox.parent
    assert paths.processing.parent == requests
    os.chmod(requests, 0)
    try:
        assert control_service._spool_folder_absent(paths.inbox) is None
        scope = GatewayControlScope("alice", "feishu", "session")
        token = control_service._STATUS_COVERAGE_GAPS.set([])
        try:
            view = control_service._snapshot_status_index(paths, scope)
            gaps = control_service._STATUS_COVERAGE_GAPS.get()
        finally:
            control_service._STATUS_COVERAGE_GAPS.reset(token)
    finally:
        os.chmod(requests, 0o700)
    assert view == (None, 0, False, None, 0, False) and gaps == ["STATUS_SPOOL_UNREADABLE"]
    assert control_service._spool_folder_absent(paths.root / "never-created" / "pending") is True


def test_concurrent_wakes_before_the_lane_starts_share_one_thread(tmp_path, monkeypatch):
    inbox = tmp_path / "spool" / "requests" / "pending"
    created, release = [], threading.Event()

    class GatedThread(threading.Thread):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            created.append(self)

        def start(self):
            if len(created) == 1:
                request_active_index.wake_active_index(inbox)  # 第一条已登记、尚未 start 时的并发唤醒
            super().start()

    monkeypatch.setattr(request_active_index, "_run_lane", lambda _inbox: release.wait(_INTERLEAVE_WAIT_SECONDS))
    monkeypatch.setattr(request_active_index, "threading", SimpleNamespace(
        Thread=GatedThread, Lock=threading.Lock, current_thread=threading.current_thread))
    try:
        request_active_index.wake_active_index(inbox)
        assert len(created) == 1
    finally:
        release.set()
        for thread in created:
            thread.join(_INTERLEAVE_WAIT_SECONDS)
        with request_active_index._STATE_LOCK:
            request_active_index._LANES.pop(str(inbox), None)
            request_active_index._LANES_AGAIN.discard(str(inbox))
