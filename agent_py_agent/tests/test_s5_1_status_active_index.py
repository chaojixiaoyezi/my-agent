"""S5-1：会话判空改读按 owner 分片的活动请求索引与覆盖前沿。

其他 owner 的在途记录再多也不读它们的正文；前沿缺口、索引缺失或损坏一律给缺口码、绝不判空闲，并唤醒后台分页重建；
外部直投的 JSON 在就绪索引发布它的同一事务里成为该 owner 的规范成员（此前派发方同样看不见它）。
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from pathlib import Path

import pytest

from agent_py_agent.agent.gateway_parts import (
    control_service,
    recovery_pending_index,
    request_ready_index,
)
from agent_py_agent.agent.gateway_parts import io as gateway_io
from agent_py_agent.agent.gateway_parts.control_service import (
    GatewayControlScope,
    build_gateway_status_snapshot,
)
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.request_owner_binding import REQUEST_OWNER_KEY
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

KEPT_VIEW = False


@pytest.fixture(autouse=True)
def _legacy_disk_layout():
    with kept_files.writable_process_scope(False):
        yield

try:  # 基线树没有该模块；测试仍可在基线上运行以做证伪对照。
    from agent_py_agent.agent.gateway_parts import request_active_index
except ImportError:  # pragma: no cover - 仅基线对照
    request_active_index = None

# 其他 owner 的在途记录数（个）：两个热目录各 150 份，都超过原全机候选上限 128。
_FOREIGN_RECORDS_COUNT = 300
# 夹杂的非 JSON 目录项数（个）。
_CLUTTER_ENTRIES_COUNT = 300
# 线程交错等待上限（秒）：只作防挂死的兜底，正常路径靠事件推进。
_INTERLEAVE_WAIT_SECONDS = 20.0


def _record(request_id, actor, conversation="session", *, status, frozen=False):
    payload = {"id": request_id, "kind": "ask", "status": status, "user_id": actor, "prompt": request_id,
               "conversation": {"channel": "feishu", "channel_conversation_id": conversation,
                                "canonical_user_id": actor, "channel_user_id": actor}}
    if frozen:
        payload[REQUEST_OWNER_KEY] = {"provider": "feishu", "owner_kind": "user", "owner_id": actor}
    return payload


@pytest.fixture
def spool(tmp_path, monkeypatch):
    paths = gateway_paths_from_root(tmp_path / "spool")
    for folder in (paths.inbox, paths.processing, paths.terminal):
        folder.mkdir(parents=True, exist_ok=True)
    wakes = []
    if request_active_index is not None:
        monkeypatch.setattr(request_active_index, "wake_active_index", wakes.append)
        monkeypatch.setattr(request_ready_index, "wake_active_index", wakes.append)
    return paths, wakes, tmp_path


def _snapshot(paths, root, actor="alice"):
    return build_gateway_status_snapshot(paths, GatewayControlScope(actor, "feishu", "session"), AgentConfig(),
                                         root / "cold-home", OwnerIdentity.provider_user("feishu", actor))


def _state(result):
    return result.get("task_status", {}).get("state")


def _drain(paths):
    if request_active_index is None:
        return
    for _step in range(1000):
        if not request_active_index.reconcile_active_slice(paths.inbox, wait=True):
            return
    raise AssertionError("活动索引重建没有收敛")


def _foreign_raw(paths, count):
    """模拟启动前已在途的大量其他 owner 记录（直接落盘，由启动核对收编）。"""
    for index in range(count):
        folder, status = (paths.processing, "processing") if index % 2 else (paths.inbox, "pending")
        payload = _record(f"foreign-{index:04d}", f"bob-{index}", status=status, frozen=bool(index % 3))
        (folder / f"foreign-{index:04d}.json").write_text(json.dumps(payload))
    for index in range(_CLUTTER_ENTRIES_COUNT):
        (paths.processing / f"junk-{index:04d}{'.chunks' if index % 2 else '.lock'}").write_text("")


def _lose_projection_apply(*_args, **_kwargs):
    raise sqlite3.OperationalError("fixture: projection apply lost after the canonical write")


def test_many_foreign_in_flight_records_keep_status_exact_without_reading_them(spool, monkeypatch):
    paths, _wakes, root = spool
    _foreign_raw(paths, _FOREIGN_RECORDS_COUNT)
    _drain(paths)
    opened, probed = [], []
    real_read, real_stamp = gateway_io.read_json_snapshot, recovery_pending_index.projection_file_stamp

    def counting_read(path, *args, **kwargs):
        opened.append(os.fsdecode(path))
        return real_read(path, *args, **kwargs)

    def counting_stamp(path):
        probed.append(os.fsdecode(path))
        return real_stamp(path)

    # 状态路径读请求正文只经 read_json_snapshot，探测原文件只经 projection_file_stamp；两个替身记下全部路径。
    monkeypatch.setattr(gateway_io, "read_json_snapshot", counting_read)
    monkeypatch.setattr(recovery_pending_index, "projection_file_stamp", counting_stamp)
    result, coverage = _snapshot(paths, root)
    assert result["ok"] is True and _state(result) == "idle", result
    assert coverage == "partial" and "coverage_gaps" not in result
    assert [name for name in opened + probed if "foreign-" in name] == []

    write_json_file_atomic(paths.processing / "mine.json", _record("mine", "alice", status="processing"))
    opened.clear()
    probed.clear()
    result, coverage = _snapshot(paths, root)
    assert result["ok"] is True and _state(result) == "running" and result["request_id"] == "mine", result
    assert any(name.endswith("mine.json") for name in opened)
    assert [name for name in opened + probed if "foreign-" in name] == []


def test_frontier_gap_reports_unknown_never_idle_and_wakes_rebuild(spool, monkeypatch):
    paths, wakes, root = spool
    _foreign_raw(paths, _FOREIGN_RECORDS_COUNT)
    _drain(paths)
    assert _state(_snapshot(paths, root)[0]) == "idle"
    with monkeypatch.context() as patch:
        patch.setattr(request_ready_index, "resolve_active_intent", _lose_projection_apply, raising=False)
        write_json_file_atomic(paths.inbox / "mine.json", _record("mine", "alice", status="pending"))
    assert (paths.inbox / "mine.json").is_file()
    wakes.clear()
    result, coverage = _snapshot(paths, root)
    assert coverage == "unknown" and result["error_code"] == "CONVERSATION_STATUS_COVERAGE_UNKNOWN", result
    assert result["coverage_gaps"] == ["STATUS_ACTIVE_INDEX_FRONTIER_GAP"] and wakes
    _drain(paths)
    result, _coverage = _snapshot(paths, root)
    assert result["ok"] is True and _state(result) == "queued", result


@pytest.mark.parametrize("damage", ["deleted", "table_dropped"])
def test_lost_index_reports_unknown_then_rebuilds(spool, damage):
    paths, wakes, root = spool
    _foreign_raw(paths, _FOREIGN_RECORDS_COUNT)
    write_json_file_atomic(paths.processing / "mine.json", _record("mine", "alice", status="processing"))
    _drain(paths)
    assert _state(_snapshot(paths, root)[0]) == "running"
    database = paths.root / "request-ready.sqlite3"
    if damage == "deleted":
        for suffix in ("", "-journal", "-wal", "-shm"):
            Path(f"{database}{suffix}").unlink(missing_ok=True)
    else:
        connection = sqlite3.connect(database)
        try:
            connection.execute("DROP TABLE active_members")
            connection.commit()
        finally:
            connection.close()
    wakes.clear()
    result, coverage = _snapshot(paths, root)
    assert coverage == "unknown" and result["error_code"] == "CONVERSATION_STATUS_COVERAGE_UNKNOWN", result
    assert result["coverage_gaps"] == ["STATUS_ACTIVE_INDEX_REBUILDING"] and wakes, result
    _drain(paths)
    result, _coverage = _snapshot(paths, root)
    assert result["ok"] is True and _state(result) == "running" and result["request_id"] == "mine", result


def test_garbage_index_is_replaced_and_never_reports_idle(spool):
    paths, _wakes, root = spool
    (paths.processing / "mine.json").write_text(json.dumps(_record("mine", "alice", status="processing")))
    # 模拟启动时已损坏的主库，避免活连接的 WAL 或页缓存提供旧的有效快照。
    database = paths.root / "request-ready.sqlite3"
    database.parent.chmod(0o700)
    database.touch(mode=0o600)
    garbage = b"not a sqlite database" * 64
    database.write_bytes(garbage)
    result, _coverage = _snapshot(paths, root)
    # 损坏的索引原样留存，当场按请求目录重建；答案来自重建后的索引，不会把在跑的请求说成空闲。
    assert result["ok"] is True and _state(result) == "running" and result["request_id"] == "mine", result
    assert [path.read_bytes() for path in paths.root.glob("request-ready.sqlite3.damaged-*")] == [garbage]


def _settle_ready_index(paths):
    """像就绪维护车道那样连续推进发现，直到本目录戳已覆盖（原生目录游标在目录变化后可能要多走一片）。"""
    for _slice in range(20):
        if not request_ready_index.reconcile_ready_slice(paths.inbox):
            return
    raise AssertionError("就绪索引发现没有收敛")


def test_external_drop_is_canonical_once_the_ready_index_publishes_it(spool):
    paths, _wakes, root = spool
    _drain(paths)
    _settle_ready_index(paths)
    assert _state(_snapshot(paths, root)[0]) == "idle"
    (paths.inbox / "dropped.json").write_text(json.dumps(_record("dropped", "alice", status="pending")))
    # 发布之前派发方也看不见这份直投：就绪索引没有它的已发布行，所以它还不算任何会话已受理的请求。
    assert request_ready_index.select_ready_requests(paths.inbox).candidates == ()
    assert _state(_snapshot(paths, root)[0]) == "idle"
    _settle_ready_index(paths)
    published = request_ready_index.select_ready_requests(paths.inbox).candidates
    assert [path.name for path, _payload in published] == ["dropped.json"]
    result, _coverage = _snapshot(paths, root)
    assert result["ok"] is True and _state(result) == "queued", result

    # 进程重启（本进程启动核对作废）：processing 里的直投由启动核对收编，读者在核对完成前不判空闲。
    (paths.processing / "dropped-2.json").write_text(json.dumps(_record("dropped-2", "alice", status="processing")))
    if request_active_index is not None:
        request_active_index._PASSES.clear()
    result, _coverage = _snapshot(paths, root)
    assert result["ok"] is True and _state(result) == "running" and result["request_id"] == "dropped-2", result


def test_several_in_flight_requests_for_one_thread_keep_multiple_active_gap(spool):
    paths, _wakes, root = spool
    _drain(paths)
    for request_id in ("first", "second"):
        write_json_file_atomic(paths.processing / f"{request_id}.json",
                               _record(request_id, "alice", status="processing"))
    result, coverage = _snapshot(paths, root)
    assert coverage == "unknown" and result["coverage_gaps"] == ["STATUS_PROCESSING_MULTIPLE_ACTIVE"], result


def test_other_owner_frontier_movement_never_changes_this_owner_coverage(spool, monkeypatch):
    paths, _wakes, root = spool
    _drain(paths)
    write_json_file_atomic(paths.processing / "mine.json", _record("mine", "alice", status="processing", frozen=True))
    scope = GatewayControlScope("alice", "feishu", "session", resolved_owner=OwnerIdentity.provider_user("feishu", "alice"))
    shards = request_active_index.status_scope_shards(scope)
    before = request_active_index.read_active_frontiers(paths.inbox, shards)
    with monkeypatch.context() as patch:
        patch.setattr(request_ready_index, "resolve_active_intent", _lose_projection_apply)
        write_json_file_atomic(paths.inbox / "bob-gap.json", _record("bob-gap", "bob", status="pending", frozen=True))
    for index in range(20):
        write_json_file_atomic(paths.inbox / f"bob-{index}.json",
                               _record(f"bob-{index}", "bob", status="pending", frozen=bool(index % 2)))
    assert request_active_index.read_active_frontiers(paths.inbox, shards) == before
    result, coverage = _snapshot(paths, root)
    assert result["ok"] is True and _state(result) == "running" and coverage == "partial", result
    bob, bob_coverage = _snapshot(paths, root, actor="bob")
    assert bob_coverage == "unknown" and bob["coverage_gaps"] == ["STATUS_ACTIVE_INDEX_FRONTIER_GAP"], bob


def _paused_reader(monkeypatch, paths, root, name):
    """读者线程第一次核读指定记录前停下，等主线程完成交错写入后再继续。"""
    paused, resume, box = threading.Event(), threading.Event(), {}
    real_record = control_service._snapshot_status_record

    def record(paths_, path, scope, **kwargs):
        if threading.current_thread().name == "status-reader" and path.name == name and not paused.is_set():
            paused.set()
            assert resume.wait(_INTERLEAVE_WAIT_SECONDS)
        return real_record(paths_, path, scope, **kwargs)

    monkeypatch.setattr(control_service, "_snapshot_status_record", record)
    reader = threading.Thread(target=lambda: box.update(result=_snapshot(paths, root)), name="status-reader")
    reader.start()
    assert paused.wait(_INTERLEAVE_WAIT_SECONDS), "读者没有到达核读点"
    return resume, reader, box


def test_claim_between_the_readers_two_lookups_is_never_reported_idle(spool, monkeypatch):
    paths, _wakes, root = spool
    _drain(paths)
    write_json_file_atomic(paths.inbox / "mine.json", _record("mine", "alice", status="pending"))
    resume, reader, box = _paused_reader(monkeypatch, paths, root, "mine.json")
    # 认领搬运已完成、claimed 正文尚未改写：processing 里的记录仍是 pending 状态。
    request_ready_index.move_pending_request(paths.inbox / "mine.json", paths.processing / "mine.json")
    resume.set()
    reader.join(_INTERLEAVE_WAIT_SECONDS)
    result, _coverage = box["result"]
    assert _state(result) != "idle", result
    assert result["ok"] is False or _state(result) == "running", result


def test_terminal_and_new_enqueue_during_the_read_are_never_reported_idle(spool, monkeypatch):
    paths, _wakes, root = spool
    _drain(paths)
    write_json_file_atomic(paths.processing / "first.json", _record("first", "alice", status="processing"))
    resume, reader, box = _paused_reader(monkeypatch, paths, root, "first.json")
    # 读者已取得成员快照、尚未核读 first：同一会话入队新请求，随后 first 结束。
    write_json_file_atomic(paths.inbox / "second.json", _record("second", "alice", status="pending"))
    write_json_file_atomic(paths.terminal / "first.json", {"id": "first", "status": "completed"})
    (paths.processing / "first.json").unlink()
    if request_active_index is not None:
        request_active_index.forget_finished_active_request(paths.inbox, "first.json")
    resume.set()
    reader.join(_INTERLEAVE_WAIT_SECONDS)
    result, _coverage = box["result"]
    assert _state(result) != "idle", result
    assert result["ok"] is False or _state(result) == "queued", result
