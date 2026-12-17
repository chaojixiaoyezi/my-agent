"""导回容量不是停服授权：三户合成安装，真实迁移数据，停服和安装都由既有替身记录。"""
from __future__ import annotations

import re
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.runtime_db.storage_generation import EXPORT_TOKEN_KEY
from agent_py_agent.agent.user_space import storage_control as control
from agent_py_agent.agent.user_space import storage_handoff as batch
from agent_py_agent.cli import update
from agent_py_agent.tests import test_storage_export_recovery as recovery
from agent_py_agent.tests import test_storage_export_rerun as rerun


@pytest.fixture
def switched(tmp_path, monkeypatch):
    ctx = recovery._three(tmp_path, monkeypatch)
    recovery._advance(ctx, monkeypatch)
    return ctx


def _space(blocks=2_000_000, files=2_000_000, unit=4096):
    # 未特权进程能用的空间与盘上总空闲刻意不同。
    return SimpleNamespace(f_bsize=unit, f_frsize=unit, f_bavail=blocks, f_favail=files,
                           f_bfree=4_000_000, f_ffree=4_000_000)


def _fail(*args, **kwargs):
    raise OSError("synthetic failure: not operator-facing")


def _unfrozen(ctx):
    assert control.pending(ctx.home) is False
    for root in ctx.roots:
        with control.runtime_snapshot(root / "runtime.db", readonly_shm=True) as db:
            assert not db.execute("SELECT 1 FROM metadata WHERE key=?", (EXPORT_TOKEN_KEY,)).fetchone()


@pytest.mark.parametrize("failure", ["bytes", "inodes", "statvfs", "estimate"])
def test_capacity_refuses_before_service_or_freeze(switched, monkeypatch, capsys, failure):
    ctx = switched
    space = _space(blocks=100 if failure == "bytes" else 2_000_000,
                   files=37 if failure == "inodes" else 2_000_000)
    monkeypatch.setattr(batch, "_capacity_statvfs", _fail if failure == "statvfs" else lambda root: space,
                        raising=False)
    if failure == "estimate":
        monkeypatch.setattr(batch, "_owner_capacity", _fail, raising=False)
    before = rerun._tree(ctx.home)
    rc, output = rerun._json(capsys)
    assert not ctx.events
    assert rc == 1 and len(output) == 1 and output[0]["code"] == "capacity_insufficient"
    message = output[0]["message"]
    assert "本次未停服、未导回、未安装" in message and "synthetic" not in message
    if failure in ("bytes", "inodes"):
        assert re.search(r"需要约 [0-9.]+ GB / [0-9]+ 个文件，现有 [0-9.]+ GB / " + str(space.f_favail), message)
        assert "请先清理磁盘再回退" in message
    else:
        assert "无法核实" in message
    assert before == rerun._tree(ctx.home)
    _unfrozen(ctx)


def test_capacity_enough_still_hands_off(switched, monkeypatch, capsys):
    ctx = switched
    probes = []
    monkeypatch.setattr(batch, "_capacity_statvfs", lambda root: probes.append(root) or _space(), raising=False)
    rc, output = rerun._json(capsys)
    assert rc == 0 and output[-1]["step"] == "handoff"
    assert len(probes) == 1 and ctx.events.count("fast_stop") == 1
    recovery._verify(ctx)


def test_check_reports_each_filesystem_without_pooling_or_stopping(switched, monkeypatch, capsys):
    ctx = switched
    package = ctx.prefix / "synthetic-older.run"
    package.write_bytes(b"inert")
    probes = []
    monkeypatch.setattr(batch, "_capacity_device", lambda root: 2 if root.is_relative_to(ctx.subject) else 1, raising=False)

    def statvfs(root):
        probes.append(root)
        return _space(blocks=2_000_000, files=51) if root == ctx.subject else _space(files=4_000_000)

    monkeypatch.setattr(batch, "_capacity_statvfs", statvfs, raising=False)
    before = rerun._tree(ctx.home)
    assert update.cmd_update(SimpleNamespace(package=package, check=True)) == 1
    message = capsys.readouterr().out
    assert "storage_export_required" in message and "导回容量" in message
    assert len(probes) == 2 and ctx.subject in probes
    assert "4000000 个" in message and "51 个" in message
    assert not ctx.events and before == rerun._tree(ctx.home)
    probes.clear()
    assert update.cmd_update(SimpleNamespace(package=package, check=False)) == 1
    refusal = capsys.readouterr().out
    assert "capacity_insufficient" in refusal and "51 个" in refusal
    assert len(probes) == 2 and not ctx.events
    assert before == rerun._tree(ctx.home)
    _unfrozen(ctx)


def test_counts_outputs_blockwise_missing_locks_and_exact_threshold(switched, monkeypatch):
    ctx = switched
    space = _space(unit=8192)
    space.f_frsize = 512
    monkeypatch.setattr(batch, "_capacity_statvfs", lambda root: space)
    disk, = batch.export_capacity((ctx.home,), pending=False)
    # 三户各 3 个核心 JSON、1 个短正文；每个独立分块。另有每户一个缺失的空锁。
    assert (disk.output_bytes, disk.output_files) == (12 * space.f_bsize, 15)
    assert disk.available_bytes == space.f_bavail * 512
    assert disk.rebind_peak >= max((root / "owner_state.sqlite3").stat().st_size for root in ctx.roots)
    assert disk.required_bytes == ((12 * 8192 + disk.rebind_peak + 1024 * 1024) * 120 + 99) // 100 + 64 * 1024**2
    assert disk.required_files == ((15 + 16) * 120 + 99) // 100 + 1000

    path = recovery._body(ctx.subject)
    path.with_name(path.name + ".lock").touch(mode=0o600)
    fewer, = batch.export_capacity((ctx.home,), pending=False)
    assert fewer.output_files == disk.output_files - 1 and fewer.output_bytes == disk.output_bytes
    path.write_bytes("原文".encode())
    present, = batch.export_capacity((ctx.home,), pending=False)
    assert present.output_files == fewer.output_files - 1 and present.output_bytes == fewer.output_bytes - 8192

    space.f_frsize = 1
    space.f_bavail, space.f_favail = present.required_bytes, present.required_files
    exact, = batch.export_capacity((ctx.home,), pending=False)
    assert exact.enough
    space.f_bavail -= 1
    short, = batch.export_capacity((ctx.home,), pending=False)
    assert not short.enough
    space.f_bavail += 1
    space.f_favail -= 1
    short, = batch.export_capacity((ctx.home,), pending=False)
    assert not short.enough


@pytest.mark.parametrize("mount", ["body", "ledger"])
def test_uncounted_destination_mount_cannot_borrow_owner_space(switched, monkeypatch, capsys, mount):
    ctx = switched
    destination = recovery._body(ctx.subject).parent if mount == "body" else control._path(ctx.home).parent
    monkeypatch.setattr(batch, "_capacity_device", lambda directory: 2 if directory == destination else 1)
    monkeypatch.setattr(batch, "_capacity_statvfs", lambda directory: _space(files=0 if directory == destination
                                                                             else 4_000_000))
    before = rerun._tree(ctx.home)
    rc, rows = rerun._json(capsys)
    assert (rc, rows[-1].get("code")) == (1, "capacity_insufficient")
    assert not ctx.events and before == rerun._tree(ctx.home)
    _unfrozen(ctx)


def test_lowered_owner_still_needs_space_for_pending_cleanup(switched, monkeypatch, capsys):
    from agent_py_agent.agent.user_space import storage_export as export

    ctx, lowered = switched, []
    restore = export.restore_storage_generation

    def after_first(path, **options):
        assert restore(path, **options)
        lowered.append(path.parent)
        raise InterruptedError

    with monkeypatch.context() as step:
        step.setattr(export, "restore_storage_generation", after_first)
        assert rerun._json(capsys)[0] == 1
    assert len(lowered) == 1 and control.pending(ctx.home)
    owner = lowered[0]
    monkeypatch.setattr(batch, "_capacity_device", lambda directory: 2 if directory.is_relative_to(owner) else 1)
    monkeypatch.setattr(batch, "_capacity_statvfs", lambda directory: _space(files=0 if directory.is_relative_to(owner)
                                                                             else 4_000_000))
    ctx.events.clear()
    before = rerun._tree(ctx.home)
    rc, rows = rerun._json(capsys)
    assert (rc, rows[-1].get("code")) == (1, "capacity_insufficient")
    assert not ctx.events and before == rerun._tree(ctx.home)
    assert rows[-1]["pending"] is True


@pytest.mark.parametrize("case", ["wal_only", "shm_only"])
def test_workspace_inventory_unreadable_then_repaired_can_handoff(switched, monkeypatch, capsys, case):
    import sqlite3
    from contextlib import closing

    ctx = switched
    runtime, local = ctx.subject / "runtime.db", ctx.subject / recovery._DB
    for path in (runtime, local):
        recovery._stop_files(path, case)
    before = rerun._tree(ctx.home)
    monkeypatch.setattr(batch, "_capacity_statvfs", lambda root: _space())
    rc, rows = rerun._json(capsys)
    assert rc == 1 and len(rows) == 1 and rows[0]["code"] == "capacity_insufficient"
    assert "无法核实" in rows[0]["message"] and rows[0]["pending"] is False
    assert not ctx.events and before == rerun._tree(ctx.home)
    # 仅夹具使工作区清单恢复可读，运行库仍旧单边；不由预检创建任何索引或丢弃已提交的 WAL。
    with closing(sqlite3.connect(local.as_uri() + "?mode=rw", uri=True)) as db:
        assert db.execute("SELECT value FROM metadata WHERE key='tail'").fetchone() == ("123",)
        assert db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
    rc, rows = rerun._json(capsys)
    assert rc == 0 and rows[-1]["step"] == "handoff" and ctx.events.count("fast_stop") == 1
    assert all(recovery._tail(path) == "123" for path in (runtime, local))
    recovery._verify(ctx)
