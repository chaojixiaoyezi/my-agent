# LLM: Batch 5B 复审接受项 B 组（T5B-05/08/11/19/20）的回归：会话判空的逐名探测在搬运夹在 lstat 与读正文之间时
#   既不漏算也不重算；终态摘成员撞上短暂占锁时有界重试、不唤醒后台；已知键审计核对期间有并发写入时不缓存旧指纹；
#   私有投影写连接没拿到写权就失败也记一次写等待。全部用真实目录与投影库，交错点用替身精确触发，不靠睡眠计时。
# 模块用途: 回归 B5B-B 组修复。
from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager

import pytest

from agent_py_agent.agent.gateway_parts import (
    control_service,
    recovery,
    request_active_index,
    request_ready_index,
)
from agent_py_agent.agent.gateway_parts.control_service import GatewayControlScope
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.recovery_pending_index import private_projection_connection
from agent_py_agent.agent.observability import health_metrics
from agent_py_agent.agent.user_space import kept_files


@pytest.fixture(autouse=True)
def _legacy_file_mode():
    with kept_files.writable_process_scope(False):
        yield

# 线程交错等待上限（秒）：只作防挂死的兜底，正常路径靠事件推进。
_INTERLEAVE_WAIT_SECONDS = 20.0
_SCOPE = GatewayControlScope("alice", "feishu", "session")


# 函数用途: 构造一份属于测试会话的请求正文。
def _record(request_id, *, status):
    return {"id": request_id, "kind": "ask", "status": status, "user_id": "alice", "prompt": request_id,
            "conversation": {"channel": "feishu", "channel_conversation_id": "session",
                             "canonical_user_id": "alice", "channel_user_id": "alice"}}


@pytest.fixture
def spool(tmp_path, monkeypatch):
    paths = gateway_paths_from_root(tmp_path / "spool")
    for folder in (paths.inbox, paths.processing, paths.terminal):
        folder.mkdir(parents=True, exist_ok=True)
    wakes = []
    monkeypatch.setattr(request_active_index, "wake_active_index", wakes.append)
    monkeypatch.setattr(request_ready_index, "wake_active_index", wakes.append)
    return paths, wakes


# 函数用途: 第一次读 trigger 的正文之前（before=True）或之后执行 action，模拟夹在探测与读正文之间的搬运。
def _around_read(monkeypatch, trigger, action, *, before):
    real = control_service._snapshot_status_record
    fired = []

    def snapshot(paths, path, scope, **kwargs):
        first = path == trigger and not fired
        if first:
            fired.append(path)
            if before:
                action()
        result = real(paths, path, scope, **kwargs)
        if first and not before:
            action()
        return result

    monkeypatch.setattr(control_service, "_snapshot_status_record", snapshot)
    return fired


# 函数用途: 以 (运行中条数, 排队条数) 返回一次逐名探测的计数。
def _counts(paths, name="mine.json"):
    result, gaps, stale = control_service._verify_status_members(paths, _SCOPE, (name,), "")
    return (result[1], result[4]), gaps, stale


# LLM: T5B-11：processing 里的运行中请求在 lstat 之后、读正文之前被反向重排队回 pending，第三次探测必须看到它（排队），
#   不能因为 lstat 已见过就跳过而报空闲。
def test_a_requeue_between_lstat_and_body_read_is_seen_in_pending(spool, monkeypatch):
    paths, _wakes = spool
    source, target = paths.processing / "mine.json", paths.inbox / "mine.json"
    write_json_file_atomic(source, _record("mine", status="processing"))

    def requeue():
        write_json_file_atomic(source, _record("mine", status="pending"))
        os.replace(source, target)

    fired = _around_read(monkeypatch, source, requeue, before=True)
    counts, gaps, stale = _counts(paths)
    assert fired and target.is_file() and not source.exists()
    assert (counts, gaps, stale) == ((0, 1), [], 0)


# LLM: T5B-19：pending 里的请求读完正文后被认领到 processing，同一请求只能算一次（按第一处读到的排队计）。
def test_a_claim_after_the_pending_read_is_counted_once(spool, monkeypatch):
    paths, _wakes = spool
    source, target = paths.inbox / "mine.json", paths.processing / "mine.json"
    write_json_file_atomic(source, _record("mine", status="pending"))

    def claim():
        os.replace(source, target)
        write_json_file_atomic(target, _record("mine", status="processing"))

    fired = _around_read(monkeypatch, source, claim, before=False)
    counts, gaps, stale = _counts(paths)
    assert fired and target.is_file()
    assert (counts, gaps, stale) == ((0, 1), [], 0)


# LLM: 读正文之前被认领（pending→processing）同样不漏：pending 一处当作没见到，processing 一处计运行中。
def test_a_claim_between_lstat_and_body_read_is_seen_in_processing(spool, monkeypatch):
    paths, _wakes = spool
    source, target = paths.inbox / "mine.json", paths.processing / "mine.json"
    write_json_file_atomic(source, _record("mine", status="pending"))

    def claim():
        os.replace(source, target)
        write_json_file_atomic(target, _record("mine", status="processing"))

    _around_read(monkeypatch, source, claim, before=True)
    assert _counts(paths) == ((1, 0), [], 0)


# LLM: 原口径不变：不可读的热文件记缺口，不计候选；没有任何热文件的成员计为无热文件。
def test_unreadable_and_absent_members_keep_their_original_outcomes(spool):
    paths, _wakes = spool
    (paths.processing / "bad.json").write_text("{not json", encoding="utf-8")
    (counts, gaps, stale) = _counts(paths, "bad.json")
    assert (counts, gaps, stale) == ((0, 0), ["STATUS_PROCESSING_RECORD_UNREADABLE"], 0)
    assert _counts(paths, "gone.json") == ((0, 0), [], 1)


# 函数用途: 把活动索引后台重建推进到收敛。
def _drain(paths):
    for _step in range(1000):
        if not request_active_index.reconcile_active_slice(paths.inbox, wait=True):
            return
    raise AssertionError("活动索引重建没有收敛")


# 函数用途: 读活动索引库里某个成员是否还在。
def _member(paths, name):
    connection = sqlite3.connect(paths.root / "request-ready.sqlite3")
    try:
        return connection.execute("SELECT name FROM active_members WHERE name=?", (name,)).fetchall()
    finally:
        connection.close()


# 函数用途: 建一个已结束（终态在、热文件已删）但仍是成员的请求。
def _finished_member(paths):
    _drain(paths)
    write_json_file_atomic(paths.processing / "mine.json", _record("mine", status="processing"))
    (paths.terminal / "mine.json").write_text(json.dumps({"id": "mine", "status": "completed"}), encoding="utf-8")
    (paths.processing / "mine.json").unlink()
    assert _member(paths, "mine.json") == [("mine.json",)]


# LLM: 在另一线程持有投影写锁，直到 release 被置位；返回 (已持锁事件, 放行事件, 线程)。
def _hold_projection_lock(paths):
    held, release = threading.Event(), threading.Event()

    def holder():
        with private_projection_connection(paths.root / "request-ready.sqlite3"):
            held.set()
            release.wait(_INTERLEAVE_WAIT_SECONDS)

    thread = threading.Thread(target=holder, daemon=True)
    thread.start()
    assert held.wait(_INTERLEAVE_WAIT_SECONDS)
    return release, thread


# LLM: T5B-08：非阻塞一次撞上占锁后有界阻塞重试一次；占锁者在截止前放手时成员当场摘掉，不唤醒后台。
def test_a_short_busy_lock_is_waited_out_without_waking_the_lane(spool, monkeypatch):
    paths, wakes = spool
    _finished_member(paths)
    wakes.clear()
    monkeypatch.setattr(request_active_index, "_ACTIVE_INDEX_FORGET_WAIT_SECONDS", _INTERLEAVE_WAIT_SECONDS)
    release, thread = _hold_projection_lock(paths)
    real = request_active_index.private_projection_connection
    calls = []

    @contextmanager
    def spy(path, **kwargs):
        calls.append(bool(kwargs.get("blocking")))
        if kwargs.get("blocking"):
            release.set()  # 第二次（阻塞重试）开始等锁：让占锁者放手
        with real(path, **kwargs) as db:
            yield db

    monkeypatch.setattr(request_active_index, "private_projection_connection", spy)
    request_active_index.forget_finished_active_request(paths.inbox, "mine.json")
    thread.join(_INTERLEAVE_WAIT_SECONDS)
    assert calls == [False, True]
    assert _member(paths, "mine.json") == [] and wakes == []


# LLM: T5B-08：占锁超过重试截止仍交后台并唤醒，成员留给后台清理（原 B5A 行为）。
def test_a_lock_held_past_the_retry_deadline_still_wakes_the_lane(spool, monkeypatch):
    paths, wakes = spool
    _finished_member(paths)
    wakes.clear()
    monkeypatch.setattr(request_active_index, "_ACTIVE_INDEX_FORGET_WAIT_SECONDS", 0.05)
    release, thread = _hold_projection_lock(paths)
    try:
        request_active_index.forget_finished_active_request(paths.inbox, "mine.json")
    finally:
        release.set()
        thread.join(_INTERLEAVE_WAIT_SECONDS)
    assert wakes == [paths.inbox] and _member(paths, "mine.json") == [("mine.json",)]


# LLM: T5B-20：完整核对期间并发写入改变了派生文件指纹时不缓存核对前的旧指纹；文件之后回到旧指纹（marker 又被删）
#   也必须重新完整核对，不能凭旧缓存判“一致”。
def test_audit_cache_never_stores_stamps_from_before_a_concurrent_write(tmp_path, monkeypatch):
    paths = gateway_paths_from_root(tmp_path / "spool")
    for folder in (paths.terminal, paths.done, paths.failed, paths.responses):
        folder.mkdir(parents=True, exist_ok=True)
    canonical = paths.terminal / "r1.json"
    canonical.write_text(json.dumps({"id": "r1"}), encoding="utf-8")
    marker = recovery._terminal_projection_marker_path(paths, "r1")
    monkeypatch.setattr(recovery, "_TERMINAL_MARKER_AUDIT_CACHE", {})
    checks = []

    def concurrent_writer_then_match(_paths, _canonical, **_kwargs):
        checks.append("full")
        if len(checks) == 1:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text("{}", encoding="utf-8")
            return True
        return False

    monkeypatch.setattr(recovery, "_terminal_projection_marker_matches", concurrent_writer_then_match)
    monkeypatch.setattr(recovery, "_terminal_projection_parked_until", lambda *_args, **_kwargs: None)
    assert recovery._terminal_marker_audit_matches(paths, canonical, 1000.0) is True
    marker.unlink()
    assert recovery._terminal_marker_audit_matches(paths, canonical, 1001.0) is False
    assert checks == ["full", "full"]


# LLM: 稳定文件的节流照旧：核对一致且指纹前后不变时缓存，下一次不再完整核对。
def test_audit_cache_still_throttles_stable_rows(tmp_path, monkeypatch):
    paths = gateway_paths_from_root(tmp_path / "spool")
    for folder in (paths.terminal, paths.done, paths.failed, paths.responses):
        folder.mkdir(parents=True, exist_ok=True)
    canonical = paths.terminal / "r1.json"
    canonical.write_text(json.dumps({"id": "r1"}), encoding="utf-8")
    monkeypatch.setattr(recovery, "_TERMINAL_MARKER_AUDIT_CACHE", {})
    checks = []
    monkeypatch.setattr(recovery, "_terminal_projection_marker_matches",
                        lambda *_args, **_kwargs: checks.append("full") or True)
    assert recovery._terminal_marker_audit_matches(paths, canonical, 1000.0) is True
    assert recovery._terminal_marker_audit_matches(paths, canonical, 1001.0) is True
    assert checks == ["full"]


# LLM: T5B-05：私有投影写连接没拿到写权就失败（非阻塞撞上占锁）也按请求到失败的时长记一次写等待；拿到写权的照旧只记一次。
def test_a_failed_projection_write_wait_is_observed(tmp_path, monkeypatch):
    histogram = health_metrics.WindowedHistogram("t", window_seconds=60.0)
    monkeypatch.setattr(health_metrics, "SQLITE_DB_WRITE_WAIT", histogram)
    path = tmp_path / "projection.sqlite3"
    held, release = threading.Event(), threading.Event()

    def holder():
        with private_projection_connection(path):
            held.set()
            release.wait(_INTERLEAVE_WAIT_SECONDS)

    thread = threading.Thread(target=holder, daemon=True)
    thread.start()
    assert held.wait(_INTERLEAVE_WAIT_SECONDS)
    try:
        with pytest.raises(BlockingIOError):
            with private_projection_connection(path, blocking=False):
                pytest.fail("锁被占用时不应拿到写连接")
    finally:
        release.set()
        thread.join(_INTERLEAVE_WAIT_SECONDS)
    assert histogram.snapshot()[str(path.absolute())]["total"] == 2
    with private_projection_connection(path) as db:
        db.execute("CREATE TABLE IF NOT EXISTS t(x)")
    assert histogram.snapshot()[str(path.absolute())]["total"] == 3
