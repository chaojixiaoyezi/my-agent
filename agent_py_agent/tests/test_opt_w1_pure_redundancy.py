"""OPT 第一批：同一观测边界内纯重复与已知到期空转唤醒的回归测试（O2/O4/O5/O6a/O7a/O11/O13）。

每组一条"冗余已去掉"的计数断言（在 b1eefff53 上失败），加一条"原保护仍在"的行为断言（两版都通过）。
"""
from __future__ import annotations

import hashlib
import os
import sys
import time
from collections import OrderedDict
from pathlib import Path

import pytest

from agent_py_agent.agent.common import nofollow_fs
from agent_py_agent.agent.conversation import message_scan
from agent_py_agent.agent.conversation.background_agents import BackgroundAgentListIndex
from agent_py_agent.agent.conversation.session_list_index import SessionListIndex
from agent_py_agent.agent.gateway_parts import io as gateway_io
from agent_py_agent.agent.gateway_parts import request_context
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.local_storage import LocalStore, schema
from agent_py_agent.agent.local_storage.control_plane_models import AgentRunRecord
from agent_py_agent.agent.memory_archive.artifact import registry
from agent_py_agent.cli import gateway_loops
from agent_py_agent.cli.gateway_loop_backoff import LaneIdle

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX dir_fd / no-follow 路径")


# ---- O2：快照链遍历复用 opener 已核对的身份 ----

# 函数用途: 统计 os.fstat 调用次数，其余行为照常。
def _count_fstat(monkeypatch):
    calls = []
    real = os.fstat

    def fstat(descriptor):
        calls.append(descriptor)
        return real(descriptor)

    monkeypatch.setattr(os, "fstat", fstat)
    return calls


@posix_only
def test_o2_walk_takes_each_level_identity_from_its_opener(tmp_path, monkeypatch):
    (tmp_path / "a" / "b").mkdir(parents=True)
    expected = tuple((info.st_dev, info.st_ino) for info in
                     (os.stat(tmp_path), os.stat(tmp_path / "a"), os.stat(tmp_path / "a" / "b")))
    calls = _count_fstat(monkeypatch)
    descriptor, identities = nofollow_fs._walk_snapshot_chain(tmp_path, ("a", "b", "leaf"), None)
    try:
        assert identities == expected
        # 三级目录各由 opener 打开后 fstat 一次；遍历器不再对同一个 FD 重复 fstat。
        assert len(calls) == 3
    finally:
        os.close(descriptor)


@posix_only
def test_o2_verification_walk_still_rejects_a_replaced_level(tmp_path):
    (tmp_path / "a" / "b").mkdir(parents=True)
    descriptor, identities = nofollow_fs._walk_snapshot_chain(tmp_path, ("a", "b", "leaf"), None)
    os.close(descriptor)
    (tmp_path / "a" / "b").rename(tmp_path / "a" / "old")
    (tmp_path / "a" / "b").mkdir()
    with pytest.raises(nofollow_fs.NoFollowPathError):
        nofollow_fs._walk_snapshot_chain(tmp_path, ("a", "b", "leaf"), identities)
    (tmp_path / "a" / "b").rmdir()
    (tmp_path / "a" / "b").symlink_to(tmp_path / "a" / "old")
    with pytest.raises(nofollow_fs.NoFollowPathError):
        nofollow_fs._walk_snapshot_chain(tmp_path, ("a", "b", "leaf"), identities)


# 函数用途: 让 os.fstat 抛出给定首因、随后一次 os.close 在真实关闭后报错，返回关闭记录。
def _fail_fstat_then_close(monkeypatch, primary):
    closed = []
    real_close = os.close

    def fstat(descriptor):
        raise primary

    def close(descriptor):
        real_close(descriptor)
        closed.append(descriptor)
        if len(closed) == 1:
            raise OSError("synthetic close failure")

    monkeypatch.setattr(os, "fstat", fstat)
    monkeypatch.setattr(os, "close", close)
    return closed


@posix_only
@pytest.mark.parametrize("opener", ["root", "child"])
def test_o2_observing_opener_keeps_primary_error_when_cleanup_also_fails(tmp_path, monkeypatch, opener):
    (tmp_path / "a").mkdir()
    parent = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY) if opener == "child" else None
    primary = OSError("synthetic opener fstat")
    try:
        closed = _fail_fstat_then_close(monkeypatch, primary)
        with pytest.raises(OSError) as caught:
            if opener == "root":
                nofollow_fs._open_verified_root(tmp_path, observations=[])
            else:
                nofollow_fs._openat_directory(parent, "a", observations=[])
        assert caught.value is primary
        assert len(closed) == 1
    finally:
        monkeypatch.undo()
        if parent is not None:
            os.close(parent)


@posix_only
def test_o2_plain_opener_cleanup_is_unchanged(tmp_path, monkeypatch):
    primary = OSError("synthetic opener fstat")
    closed = _fail_fstat_then_close(monkeypatch, primary)
    try:
        with pytest.raises(OSError) as caught:
            nofollow_fs._open_verified_root(tmp_path)
        # 不带 observations 的普通调用保持原清理：关闭失败照旧上抛，首因挂在 __context__。
        assert caught.value is not primary and caught.value.__context__ is primary
        assert len(closed) == 1
    finally:
        monkeypatch.undo()


# ---- O4：被动只读连接只在打开前做一次 require_plain_sqlite_files ----

# 函数用途: 建一个有数据的本地库并包装 schema 里的 plain-file 检查，返回 (store, 调用记录)。
def _store_with_counted_plain_check(tmp_path, monkeypatch, after_check=None):
    store = LocalStore(tmp_path / "local.db")
    store.upsert_agent_run(AgentRunRecord(run_id="r", root_task_id="t"))
    calls = []
    original = schema.require_plain_sqlite_files

    def counted(db, **kwargs):
        original(db, **kwargs)
        calls.append(Path(db))
        if after_check is not None:
            after_check(Path(db))

    monkeypatch.setattr(schema, "require_plain_sqlite_files", counted)
    return store, calls


@posix_only
def test_o4_passive_connection_checks_plain_files_once_before_open(tmp_path, monkeypatch):
    store, calls = _store_with_counted_plain_check(tmp_path, monkeypatch)
    with store._passive_connection() as conn:
        assert conn.execute("SELECT 1").fetchone()[0] == 1
    assert calls == [store.db_path]


@posix_only
def test_o4_sidecar_swapped_after_pre_open_check_is_still_refused(tmp_path, monkeypatch):
    outside = tmp_path / "outside-journal"
    outside.write_bytes(b"")

    # 打开前检查刚通过就把 -journal 换成链接：交出连接前的 verify_read 仍须拒绝。
    def swap(db):
        Path(f"{db}-journal").symlink_to(outside)

    store, calls = _store_with_counted_plain_check(tmp_path, monkeypatch, after_check=swap)
    entered = []
    with pytest.raises((OSError, ValueError)):
        with store._passive_connection():
            entered.append(True)
    assert not entered and calls == [store.db_path]


# ---- O5：无清单的转写本读者不重复第二次路径身份 ----

# 函数用途: 包装热文件路径身份观测并计数。
def _count_identity(monkeypatch):
    calls = []
    original = message_scan._hot_transcript_identity

    def counted(path, root):
        calls.append(path)
        return original(path, root)

    monkeypatch.setattr(message_scan, "_hot_transcript_identity", counted)
    return calls


@pytest.mark.parametrize("with_root", [False, True])
def test_o5_reader_without_manifest_observes_hot_identity_once(tmp_path, monkeypatch, with_root):
    if with_root and sys.platform == "win32":
        pytest.skip("受信 root 分支要求 POSIX dir_fd")
    path = tmp_path / "threads" / "t1.jsonl"
    path.parent.mkdir()
    path.write_bytes(b'{"n": 1}\n{"n": 2}\n')
    calls = _count_identity(monkeypatch)
    with message_scan.TranscriptReader(path, root=tmp_path if with_root else None) as reader:
        assert reader.manifest is None and reader.complete_end == path.stat().st_size
    assert len(calls) == 1


def test_o5_reader_still_rejects_hot_file_replaced_before_identity_check(tmp_path, monkeypatch):
    path = tmp_path / "t1.jsonl"
    path.write_bytes(b'{"n": 1}\n')
    original_open = message_scan._open_hot_transcript
    replaced = []

    # 每次打开后立即把热文件换成新 inode：打开的句柄与路径身份永远不符，四次尝试后拒绝。
    def open_then_replace(target, root):
        handle = original_open(target, root)
        fresh = target.with_name("fresh.jsonl")
        fresh.write_bytes(b'{"n": 9}\n')
        os.replace(fresh, target)
        replaced.append(True)
        return handle

    monkeypatch.setattr(message_scan, "_open_hot_transcript", open_then_replace)
    with pytest.raises(message_scan.DataCorruptionError):
        message_scan.TranscriptReader(path)
    assert len(replaced) == 4


# ---- O6a：允许根只解析一次 ----

def test_o6a_allowed_root_check_does_not_reresolve_roots(tmp_path, monkeypatch):
    root = (tmp_path / "work").resolve()
    root.mkdir()

    # 函数用途: 禁止任何路径解析，证明比较只用调用方给的已解析根。
    def no_resolve(self, strict=False):
        raise AssertionError(f"unexpected resolve of {self}")

    monkeypatch.setattr(Path, "resolve", no_resolve)
    assert registry._is_under_allowed_root(root / "out" / "a.txt", (root,)) is True
    assert registry._is_under_allowed_root(tmp_path / "elsewhere" / "a.txt", (root,)) is False


@posix_only
def test_o6a_symlink_escape_is_still_blocked(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (tmp_path / "outside").mkdir()
    (work / "link").symlink_to(tmp_path / "outside")
    roots = (work.resolve(),)
    resolved = registry._resolve_ref("link/report.md", roots)
    assert resolved.path is None and resolved.status == "blocked_outside_workspace"
    inside = registry._resolve_ref("report.md", roots)
    assert inside.path == work.resolve() / "report.md" and inside.status == "missing"


# ---- O7a：后台代理列表索引只解析一次根 ----

def test_o7a_background_index_resolves_root_once_with_unchanged_scope(tmp_path, monkeypatch):
    root = tmp_path / "threads"
    root.mkdir()
    canonical = root.resolve()
    original = Path.resolve
    calls = []

    # 函数用途: 只统计对索引根本身的解析。
    def counted(self, strict=False):
        if self == root:
            calls.append(1)
        return original(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", counted)
    background = BackgroundAgentListIndex(root, reader=lambda path: ({}, None))
    assert len(calls) == 1
    assert background.scope == hashlib.sha256(f"{canonical}:background_agents_v2".encode()).hexdigest()[:24]
    plain = SessionListIndex(root, kind="thread", reader=lambda path: ({}, None))
    assert plain.scope == hashlib.sha256(f"{canonical}:thread".encode()).hexdigest()[:24]


# ---- O11：历史修复车道按精确到期声明空载 ----

# 函数用途: 建跳过构造器的派发者替身，修复段本体与提交门都直通，修复队列换成空的私有副本。
@pytest.fixture
def history_lane(monkeypatch):
    monkeypatch.setattr(request_context, "_HISTORY_REPAIR_QUEUE", OrderedDict())
    monkeypatch.setattr(request_context, "_HISTORY_REPAIR_RUNNING", set())
    monkeypatch.setattr(gateway_loops, "_maintain_gateway_history_repairs", lambda: None)
    dispatcher = object.__new__(gateway_loops._RequestDispatcher)
    dispatcher._commit_background_segment = lambda operation, watermark: operation()
    dispatcher.paths = None
    dispatcher.bootstrap_agent = None
    return dispatcher


# 函数用途: 放一个等待复查器，下次复查在 seconds 秒后。
def _sweep_due_in(dispatcher, seconds):
    sweep = gateway_loops._GatewayHistoryWaitSweep()
    sweep._next_at = time.monotonic() + seconds
    dispatcher._history_wait = sweep
    return sweep


def test_o11_idle_lane_waits_until_next_history_recheck(history_lane):
    _sweep_due_in(history_lane, 10.0)
    wait = history_lane._history_repair_lane_step()
    assert isinstance(wait, LaneIdle) and float(wait) == gateway_loops._LOCK_SIDECAR_SLICE_PAUSE_SECONDS
    assert 5.0 < wait.due_seconds <= 10.0


def test_o11_idle_lane_never_sleeps_past_earliest_repair_retry(history_lane):
    _sweep_due_in(history_lane, 10.0)
    request_context._HISTORY_REPAIR_QUEUE[("root", "t1")] = (object(), 1, time.monotonic() + 6.0, "")
    wait = history_lane._history_repair_lane_step()
    assert isinstance(wait, LaneIdle) and 3.0 < wait.due_seconds <= 6.0
    # 更早的重试只把空载上限压到原 0.5 s 节拍，不会比原来更早醒。
    request_context._HISTORY_REPAIR_QUEUE[("root", "t2")] = (object(), 1, time.monotonic() + 0.1, "")
    wait = history_lane._history_repair_lane_step()
    assert isinstance(wait, LaneIdle) and wait.due_seconds == gateway_loops._LOCK_SIDECAR_SLICE_PAUSE_SECONDS


def test_o11_due_repair_blocked_by_parallelism_keeps_base_cadence(history_lane):
    _sweep_due_in(history_lane, 10.0)
    request_context._HISTORY_REPAIR_QUEUE[("root", "t1")] = (object(), 0, 0.0, "")
    request_context._HISTORY_REPAIR_RUNNING.update(
        ("root", f"busy{number}") for number in range(request_context._HISTORY_REPAIR_PARALLELISM))
    wait = history_lane._history_repair_lane_step()
    assert not isinstance(wait, LaneIdle) and wait == gateway_loops._LOCK_SIDECAR_SLICE_PAUSE_SECONDS


def test_o11_empty_queue_without_recheck_has_no_due_bound(history_lane):
    wait = history_lane._history_repair_lane_step()
    assert isinstance(wait, LaneIdle) and wait.due_seconds is None


def test_o11_segment_failure_keeps_error_backoff(history_lane, monkeypatch):
    def broken():
        raise RuntimeError("synthetic repair failure")

    monkeypatch.setattr(gateway_loops, "_maintain_gateway_history_repairs", broken)
    wait = history_lane._history_repair_lane_step()
    assert not isinstance(wait, LaneIdle) and wait >= gateway_loops._LOCK_SIDECAR_SLICE_PAUSE_SECONDS


def test_o11_enqueue_still_wakes_the_lane(monkeypatch):
    monkeypatch.setattr(request_context, "_HISTORY_REPAIR_QUEUE", OrderedDict())
    monkeypatch.setattr(request_context, "_HISTORY_REPAIR_FAILURES", OrderedDict())
    woken = []
    unregister = request_context.register_history_repair_waker(lambda: woken.append(True))
    try:
        store = type("Store", (), {"storage": type("Storage", (), {"root": "/owner"})()})()
        assert request_context._schedule_history_repair(store, "t1") is True
    finally:
        unregister()
    assert woken == [True]
    assert request_context.gateway_history_repair_due_seconds() == 0.0


# ---- O13：心跳队列年龄每个文件只 stat 一次 ----

# 函数用途: 原实现（glob + is_file + stat）作为同一解释器上的语义参照。
def _reference_oldest_age(path, now):
    try:
        mtimes = [item.stat().st_mtime for item in path.glob("*.json") if item.is_file()]
    except OSError:
        return 0.0
    return round(now - min(mtimes), 3) if mtimes else 0.0


@posix_only
def test_o13_queue_ages_match_original_semantics_without_glob(tmp_path, monkeypatch):
    paths = gateway_paths_from_root((tmp_path / "gateway").resolve())
    paths.inbox.mkdir(parents=True)
    now = 2_000_000_000.0
    target = tmp_path / "linked-target.json"
    target.write_text("{}")
    os.utime(target, (now - 70, now - 70))
    # 点号开头的 .hidden.json 最老（80）：两种实现都须计入；大写 .JSON 更老（100）但不匹配；txt、目录、断链不算。
    for name, age in (("a.json", 30), ("b.json", 10), (".hidden.json", 80), ("c.JSON", 100), ("note.txt", 90)):
        item = paths.inbox / name
        item.write_text("{}")
        os.utime(item, (now - age, now - age))
    (paths.inbox / "dir.json").mkdir()
    (paths.inbox / "link.json").symlink_to(target)
    (paths.inbox / "broken.json").symlink_to(tmp_path / "missing-target.json")
    expected = {
        "oldest_pending_age_seconds": _reference_oldest_age(paths.inbox, now),
        "oldest_processing_age_seconds": _reference_oldest_age(paths.processing, now),
    }
    assert expected == {"oldest_pending_age_seconds": 80.0, "oldest_processing_age_seconds": 0.0}
    monkeypatch.setattr(gateway_io.time, "time", lambda: now)

    def no_glob(self, pattern, **kwargs):
        raise AssertionError("queue ages must not glob and re-stat every entry")

    monkeypatch.setattr(Path, "glob", no_glob)
    assert gateway_io.gateway_queue_ages(paths) == expected
    (paths.inbox / ".hidden.json").unlink()
    # 去掉最老项后由跟随链接的目标（70）决定，跟随语义同原 Path.stat。
    assert gateway_io.gateway_queue_ages(paths)["oldest_pending_age_seconds"] == 70.0


@posix_only
def test_o13_entry_removed_after_listing_is_skipped(tmp_path, monkeypatch):
    paths = gateway_paths_from_root((tmp_path / "gateway").resolve())
    paths.inbox.mkdir(parents=True)
    now = 2_000_000_000.0
    for name, age in (("kept.json", 20), ("gone.json", 99)):
        item = paths.inbox / name
        item.write_text("{}")
        os.utime(item, (now - age, now - age))
    real_scandir = os.scandir

    # 类用途: 已读完的目录项列表，按 scandir 的上下文协议交还。
    class Listed:
        def __init__(self, entries):
            self.entries = entries

        def __enter__(self):
            return iter(self.entries)

        def __exit__(self, *exc_info):
            return False

    # 函数用途: 先读完目录项（类型已随目录项给出），再在 stat 之前把 gone.json 移走，模拟列出后被认领。
    def scandir(path):
        with real_scandir(path) as iterator:
            entries = list(iterator)
        if Path(path) == paths.inbox:
            (paths.inbox / "gone.json").unlink()
        return Listed(entries)

    monkeypatch.setattr(gateway_io.time, "time", lambda: now)
    monkeypatch.setattr(os, "scandir", scandir)
    assert gateway_io.gateway_queue_ages(paths)["oldest_pending_age_seconds"] == 20.0
