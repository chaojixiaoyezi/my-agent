"""S3-8c：只读投影观测到回滚日志库正在退役或重建的 -journal 时，不再判本轮失效。

S3 macOS 门（60 会话、30 分钟、S3 顶）仍记到 6 次 projection_generation_changed（门要求 0），都来自 request-ready /
终态投影这类回滚日志库的读（库头 18–19 字节为 1）：
- 5 次 "readonly SQLite sidefile unlinked during observation"：lstat 看到的 -journal 已无链接（提交时 SQLite 正在删它）；
- 1 次 "readonly SQLite file changed during observation"：-journal 在两次观测之间被删后重建。
两者都是回滚日志库提交的正常生命周期（S3-8a 已不把侧车身份当代次权威）。WAL/SHM 只在最后一个连接关闭时退役，
无链接或身份变化的观测仍只使本轮失效（可重试），由 hc65 的用例锁定。

锁定：
- 读期间看到无链接的 -journal（提交时正被删除）照常读出已提交数据。
- 两次观测之间被重建的 -journal 按第二次观测计入，照常读出。
- 仍然拒绝：多链接的侧车（可能经硬链接产生副作用）；主库在两次观测之间换了身份。
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.io.readonly_sqlite import (
    ProjectionReadUnavailableError,
    readonly_sqlite_connection,
)


def _prepare(path):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE proof(value INTEGER)")
        db.execute("INSERT INTO proof VALUES (17)")
        db.commit()


# 类用途: 真实 lstat 结果的只读视图，只改指定字段（模拟观测瞬间的竞态）。
class _Observed:
    def __init__(self, info, **override):
        self._info, self._override = info, override

    def __getattr__(self, name):
        return self._override[name] if name in self._override else getattr(self._info, name)


def _patch_lstat(monkeypatch, matches, transform):
    original = Path.lstat
    calls = []

    def lstat(self, *args, **kwargs):
        info = original(self, *args, **kwargs)
        if matches(str(self)):
            calls.append(str(self))
            return transform(info, len(calls))
        return info

    monkeypatch.setattr(Path, "lstat", lstat)
    return calls


def _read(path):
    with readonly_sqlite_connection(path, blocking=False, stable_wal_snapshot=True) as reader:
        reader.execute("BEGIN")
        value = reader.execute("SELECT value FROM proof").fetchone()
        reader.rollback()
    return value


# (b1) 写者持 RESERVED、-journal 存在；观测到它已无链接（提交时正被删除），读照常完成。
def test_unlinked_journal_seen_mid_retirement_does_not_invalidate_the_read(tmp_path, monkeypatch):
    path = tmp_path / "private" / "projection.db"
    _prepare(path)
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE proof SET value=99")
        assert os.path.exists(f"{path}-journal")
        calls = _patch_lstat(monkeypatch, lambda name: name.endswith("-journal"),
                             lambda info, _count: _Observed(info, st_nlink=0))
        assert _read(path) == (17,)
        writer.rollback()
    assert calls


# (b2) 同一侧车两次观测之间被删后重建（身份不同），按第二次观测计入，读照常完成。
def test_sidecar_recreated_between_two_observations_does_not_invalidate_the_read(tmp_path, monkeypatch):
    path = tmp_path / "private" / "projection.db"
    _prepare(path)
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE proof SET value=99")
        calls = _patch_lstat(monkeypatch, lambda name: name.endswith("-journal"),
                             lambda info, count: _Observed(info, st_ino=info.st_ino + count))
        assert _read(path) == (17,)
        writer.rollback()
    assert len(calls) >= 2


# (b3) 守护：多链接的侧车仍被拒绝。
def test_multiply_linked_sidecar_is_still_rejected(tmp_path, monkeypatch):
    path = tmp_path / "private" / "projection.db"
    _prepare(path)
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE proof SET value=99")
        _patch_lstat(monkeypatch, lambda name: name.endswith("-journal"),
                     lambda info, _count: _Observed(info, st_nlink=2))
        with pytest.raises(ProjectionReadUnavailableError) as failed:
            _read(path)
        writer.rollback()
    assert failed.value.reason == "projection_path_unverified"


# (b4) 守护：主库在同一次代次观测的两次 lstat 之间换了身份，仍判本轮失效。
def test_main_database_identity_change_still_invalidates_the_read(tmp_path, monkeypatch):
    path = tmp_path / "private" / "projection.db"
    _prepare(path)
    target = str(path)
    # 第 1 次是连接前的身份读取，第 2、3 次是代次观测的前后两次：只让第 3 次看到新身份。
    _patch_lstat(monkeypatch, lambda name: name == target,
                 lambda info, count: _Observed(info, st_ino=info.st_ino + 1) if count == 3 else info)
    with pytest.raises(ProjectionReadUnavailableError) as failed:
        _read(path)
    assert failed.value.reason == "projection_generation_changed"
