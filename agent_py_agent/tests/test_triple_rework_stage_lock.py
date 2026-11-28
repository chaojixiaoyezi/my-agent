"""三方审计 H15 / Neon P1-5 回归：分拍压缩暂存锁文件的平台差异与清扫竞态。

- H15：无 flock 的平台（Windows）旧实现照样建出并打开 .stage.lock，完成/放弃时在关闭自己的 FD 之前删除它；
  非共享删除语义拒绝删除、_discard 吞掉错误、清扫在无 fcntl 时整体跳过 → 每个 token 永久漂一个锁文件。
  这里在 POSIX 上把模块看到的 fcntl 置空，并把模块看到的 os 换成“路径还有打开的 FD 就拒绝 unlink”的非共享删除语义，
  用真实 compact_index_page 走完成 / 放弃 / 续拍三条路径，要求零残留。
- P1-5：清扫者在 open 与 stat 之间锁路径被删时，旧实现一个 except FileNotFoundError 同时跳过身份核对和新鲜度门，
  删掉正在用的新鲜 staging；现在锁路径缺失即视为不持有活锁，返回 False。
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.user_space import home_index_compact as compact
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.storage_lanes import StorageLaneBudget


def _index(tmp_path, rows=40):
    home = replace(home_paths(tmp_path / "home"), owner_id="local/main")
    path = home.global_index_active_tasks_jsonl
    path.parent.mkdir(parents=True)
    path.write_text("".join(json.dumps(dict(owner_id="local/main", task_id=str(n % 5), status=str(n))) + "\n"
                            for n in range(rows)))
    return path


def _stages(path):
    return sorted(p.name for p in path.parent.iterdir() if ".stage." in p.name)


def _budget():
    return StorageLaneBudget(7, 2048, None)


# LLM: 只替换 home_index_compact 模块看到的 os：其余调用原样转发真实 os，唯独 unlink 在该路径还有本模块打开的 FD 时
#   按 Windows 非共享删除报 PermissionError（与 _discard 在真实 Windows 上吞掉的错误同型）。
# 类用途: 模拟非共享删除句柄语义的 os 代理，记录被拒的删除。
class _NonShareDeleteOs:
    def __init__(self):
        self.open_paths: dict[int, str] = {}
        self.refused: list[str] = []

    def __getattr__(self, name):
        return getattr(os, name)

    def open(self, path, flags, mode=0o777, *args, **kwargs):
        fd = os.open(path, flags, mode, *args, **kwargs)
        self.open_paths[fd] = os.path.abspath(path)
        return fd

    def close(self, fd):
        self.open_paths.pop(fd, None)
        return os.close(fd)

    def unlink(self, path, *args, **kwargs):
        if os.path.abspath(path) in self.open_paths.values():
            self.refused.append(os.path.basename(path))
            raise PermissionError(13, "file is open without FILE_SHARE_DELETE", str(path))
        return os.unlink(path, *args, **kwargs)


@pytest.fixture
def no_flock(monkeypatch):
    fake_os = _NonShareDeleteOs()
    monkeypatch.setattr(compact, "fcntl", None)
    monkeypatch.setattr(compact, "os", fake_os)
    return fake_os


# 函数用途: 从给定游标续拍到完成，返回每拍之后目录里出现过的锁文件名（供核对“从未建出”）。
def _run_to_completion(path, cursor):
    seen_locks = set()
    for _ in range(100):
        receipt = compact.compact_index_page(path, cursor=cursor, budget=_budget())
        seen_locks.update(name for name in _stages(path) if name.endswith(".stage.lock"))
        cursor = receipt["cursor"]
        if receipt["complete"]:
            return seen_locks
    raise AssertionError("compaction did not converge")


def test_no_flock_completion_leaves_no_stage_lock(tmp_path, no_flock):
    path = _index(tmp_path)
    seen_locks = _run_to_completion(path, {})
    assert _stages(path) == [] and no_flock.refused == [] and no_flock.open_paths == {}
    assert seen_locks == set()  # 无 flock 平台从未建出锁文件
    assert len(path.read_text().splitlines()) == 5  # 规范 JSONL 照常发布


def test_no_flock_abandoned_fresh_page_leaves_no_stage_lock(tmp_path, no_flock, monkeypatch):
    path = _index(tmp_path)
    monkeypatch.setattr(sqlite_pool, "open_budgeted_sqlite",
                        lambda *_a, **_k: (_ for _ in ()).throw(OSError("sqlite capacity refused")))
    with pytest.raises(OSError):
        compact.compact_index_page(path, cursor={}, budget=_budget())
    assert _stages(path) == [] and no_flock.refused == [] and no_flock.open_paths == {}


def test_no_flock_resumed_page_failure_keeps_stage_then_completes_clean(tmp_path, no_flock, monkeypatch):
    path = _index(tmp_path)
    first = compact.compact_index_page(path, cursor={}, budget=_budget())
    token = first["cursor"]["token"]
    assert f".{path.name}.{token}.stage.sqlite3" in _stages(path)
    real = sqlite_pool.open_budgeted_sqlite
    monkeypatch.setattr(sqlite_pool, "open_budgeted_sqlite",
                        lambda *_a, **_k: (_ for _ in ()).throw(OSError("transient")))
    with pytest.raises(OSError):
        compact.compact_index_page(path, cursor=first["cursor"], budget=_budget())
    assert f".{path.name}.{token}.stage.sqlite3" in _stages(path)  # 续拍出错保留暂存给下一拍
    monkeypatch.setattr(sqlite_pool, "open_budgeted_sqlite", real)
    seen_locks = _run_to_completion(path, first["cursor"])
    assert _stages(path) == [] and no_flock.refused == [] and no_flock.open_paths == {}
    assert seen_locks == set()
    assert len(path.read_text().splitlines()) == 5


def test_no_flock_completion_removes_legacy_lock_of_its_own_token(tmp_path, no_flock):
    # 旧版本在该平台留下的同 token 锁文件：本 token 收尾时不再有自己打开的 FD，按原组清理一并删掉。
    path = _index(tmp_path)
    first = compact.compact_index_page(path, cursor={}, budget=_budget())
    legacy = path.with_name(f".{path.name}.{first['cursor']['token']}.stage.lock")
    legacy.write_bytes(b"")
    cursor = first["cursor"]
    for _ in range(100):
        receipt = compact.compact_index_page(path, cursor=cursor, budget=_budget())
        cursor = receipt["cursor"]
        if receipt["complete"]:
            break
    else:
        raise AssertionError("compaction did not converge")
    assert _stages(path) == [] and no_flock.refused == []


@pytest.mark.skipif(compact.fcntl is None, reason="POSIX flock required")
def test_lock_path_unlinked_between_open_and_stat_keeps_fresh_staging(tmp_path, monkeypatch):
    path = _index(tmp_path)
    stem = f".{path.name}.{'e' * 32}"
    staging = path.with_name(stem + ".stage.sqlite3")
    output = path.with_name(stem + ".stage.jsonl")
    lock = path.with_name(stem + ".stage.lock")
    for item in (staging, output, lock):
        item.write_bytes(b"x")  # staging 刚被本拍 touch：新鲜、仍在用
    real_fcntl = compact.fcntl

    def flock_then_lose_path(fd, operation):
        real_fcntl.flock(fd, operation)
        os.unlink(lock)  # 另一个清扫者在本清扫者 open 之后、stat 之前删掉了锁路径

    monkeypatch.setattr(compact, "fcntl", SimpleNamespace(
        LOCK_EX=real_fcntl.LOCK_EX, LOCK_NB=real_fcntl.LOCK_NB, LOCK_SH=real_fcntl.LOCK_SH,
        flock=flock_then_lose_path))
    cutoff = time.time() - compact.COMPACT_COOLDOWN_SECONDS
    assert compact._retire_stage_group(path, stem, cutoff) is False
    assert staging.exists() and output.exists()
