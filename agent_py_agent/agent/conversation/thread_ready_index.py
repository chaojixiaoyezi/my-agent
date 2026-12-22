"""会话拍的文件定位投影。SQL 只选路径，准入、任务状态、确认仍读原文件。"""
from __future__ import annotations

import math
import os
import sqlite3
import weakref
from contextlib import contextmanager

from ..common.cache_freshness import cache_entry_trustworthy
from .store_index import _SCAN_INDEX_REGISTRY_LOCK, _canonical_scan_name, _directory_fingerprint

# 各 Store 仍独立管理负载缓存；同进程的发布者只通知相同目录，目录不由注册表保活。
_ACTIVE = weakref.WeakValueDictionary()
# 单目录最多积累的变更数，超过则放弃旧视图；不截掉任何实际候选。
_MAX_CHANGED_FILES_COUNT = 512


class _Directory:
    """复用原 ScanIndex 的锁；空目录不开库。SQLite 临时库不落永久文件，不保存正文。"""

    def __init__(self, lock, stamp):
        self.lock = lock
        self.stamp = stamp
        self.unverified_since_ns: int | None = max(stamp[2:])
        self.pid = os.getpid()
        self.db = None
        self.dirty = set()
        self.writers = 0
        self.revision = object()

    def put(self, name, row):
        if row is None:
            if self.db is not None:
                self.db.execute("DELETE FROM files WHERE name=?", (name,))
            return
        if self.db is None:
            # SQLite 空文件名使用私有临时页，超出缓存后可溢写；关闭即删除。
            self.db = sqlite3.connect("", check_same_thread=False, isolation_level=None)
            weakref.finalize(self, self.db.close)
            self.db.execute("PRAGMA cache_size=-128")
            self.db.execute("CREATE TABLE files(name TEXT PRIMARY KEY, thread TEXT, due REAL) WITHOUT ROWID")
            self.db.execute("CREATE INDEX by_thread ON files(thread,due,name)")
        self.db.execute("INSERT OR REPLACE INTO files VALUES(?,?,?)", (name, *row))

    def select(self, thread, due_before):
        if self.db is None:
            return []
        # 未能定位的坏账仍交给原读取器报告，不能把读取失败记成永久不归属。
        sql = "SELECT name FROM files WHERE thread IN (?, '')"
        args = (thread,)
        if due_before is not None:
            sql += " AND due<=?"
            args += (due_before,)
        return [row[0] for row in self.db.execute(sql + " ORDER BY name", args)]


def _active(directory):
    with _SCAN_INDEX_REGISTRY_LOCK:
        view = _ACTIVE.get(directory)
    return view if view is not None and view.pid == os.getpid() else None


@contextmanager
def changing(path):
    """只记变更文件名，失败、重放、交叠写和 best-effort 删除都由读者核实最终结果。"""
    view = _active(path.parent.absolute())
    if view is None:
        yield
        return
    before = _directory_fingerprint(path.parent)
    with view.lock:
        if (not view.writers and view.stamp != before) or len(view.dirty) >= _MAX_CHANGED_FILES_COUNT:
            view.stamp = None
        if view.stamp is not None:
            view.dirty.add(path.name)
        view.revision = object()
        view.writers += 1
    try:
        yield
    finally:
        after = _directory_fingerprint(path.parent)
        with view.lock:
            view.writers -= 1
            view.revision = object()
            if view.stamp is not None and not view.writers:
                view.stamp = after
                if after is not None and view.unverified_since_ns is None:
                    view.unverified_since_ns = max(after[2:])


def _locator(indexes, index, path, reader, identity_key, usable, project):
    ok, payload, _ = indexes.read(index, path, reader, identity_key=identity_key, use_index=usable)
    if not ok or payload is None:
        try:
            path.lstat()
        except FileNotFoundError:
            return None
        except OSError:
            pass
        return "", -math.inf
    if project is not None:
        try:
            return project(payload)
        except (TypeError, ValueError, OverflowError):
            return "", -math.inf
    return str(payload.get("thread_id") or ""), -math.inf


def _select(view, directory, stamp, thread, due_before, locate, names_due):
    with view.lock:
        if view.stamp is None or (not view.writers and view.stamp != stamp):
            return None
        revision = view.revision
        changes = set(view.dirty)
        known = None
        since = view.unverified_since_ns
        if since is not None and (names_due is None or names_due(since)):
            known = {row[0] for row in view.db.execute("SELECT name FROM files")} if view.db is not None else set()
    if known is not None:
        # 两个发布者同拍改目录时，写后 stamp 不能证明只有本次名字变动。只补名字差集，不重读已知正文。
        current_ns = max(stamp[2:])
        settled = (names_due is not None and current_ns == since) or cache_entry_trustworthy(current_ns)
        live = set(os.listdir(directory))
        added = {name for name in live - known if name.endswith(".json") and _canonical_scan_name(name, "*.json")}
        difference = (known - live) | added
        changes.update(difference)
    # 锁外只读有变动的准确路径；不在 SQL 或存储缓存锁内打开文件。
    rows = []
    for name in changes:
        path = directory / name
        try:
            path.lstat()
        except FileNotFoundError:
            rows.append((name, None))
        except OSError:
            rows.append((name, ("", -math.inf)))
        else:
            rows.append((name, locate(path)))
    with view.lock:
        if view.revision is revision and not view.writers:
            for name, row in rows:
                view.put(name, row)
            view.dirty.clear()
            if known is not None:
                view.unverified_since_ns = None if settled else current_ns
        elif known is not None:
            view.dirty.update(difference)
        if view.stamp is None:
            return None
        names = view.select(thread, due_before)
        if view.dirty:
            names = sorted(set(names) | view.dirty)
    return [directory / name for name in names]


def selected_paths(indexes, index, directory, thread, reader, identity_key, *, on_entry=None,
                   project=None, due_before=None, unreadable=None, names_due=None):
    """按真实目录版本复用定位；未跟踪的变更、冷启动、错误沿原目录入口核对。"""
    key = directory.absolute()
    prior = _active(key)
    stamp = _directory_fingerprint(directory)
    if prior is not None and stamp is not None and on_entry is None:
        try:
            paths = _select(prior, directory, stamp, thread, due_before,
                            lambda path: _locator(indexes, index, path, reader, identity_key, True, project), names_due)
            if paths is not None:
                index.thread_files = prior
                return paths, True
        except (OSError, sqlite3.Error, UnicodeError):
            with prior.lock:
                prior.stamp = None
    paths = index.ordered_paths(directory, "*.json", on_entry=on_entry, unreadable=unreadable)
    usable = indexes.usable(index, key=index.name, directory=directory, pattern="*.json")
    if stamp is None or paths is not index._order_paths or (not usable and len(paths) <= index.max_entries):
        return paths, usable
    view = _Directory(index._lock, stamp)
    try:
        for path in paths:
            view.put(path.name, _locator(indexes, index, path, reader, identity_key, usable, project))
        selected = [directory / name for name in view.select(thread, due_before)]
    except (sqlite3.Error, UnicodeError):
        return paths, usable
    if stamp == _directory_fingerprint(directory):
        with _SCAN_INDEX_REGISTRY_LOCK:
            if _ACTIVE.get(key) is prior:
                _ACTIVE[key] = view
                index.thread_files = view
    return selected, usable
