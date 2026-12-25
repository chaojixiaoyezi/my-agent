"""导回容量不是停服授权：三户合成安装，真实迁移数据，停服和安装都由既有替身记录。"""
from __future__ import annotations

KEPT_VIEW = False

import re
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.runtime_db.storage_generation import EXPORT_TOKEN_KEY
from agent_py_agent.agent.user_space import owner_state as state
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


# 2026-12-25 用备份恢复出来的目录退版：目录换过了，核对没过，却说成“无法核实磁盘空间”，让人去腾一块并不缺的盘。
def test_a_check_of_the_data_that_fails_is_named_and_not_called_a_full_disk(switched, monkeypatch, capsys):
    ctx = switched

    def replaced(*_args, **_kwargs):
        raise state.OwnerStateError("OWNER_STATE_EXPORT_INVENTORY_UNCONFIRMED")

    monkeypatch.setattr(batch, "_owner_capacity", replaced)
    before = rerun._tree(ctx.home)
    rc, output = rerun._json(capsys)
    message = output[0]["message"]
    assert (rc, len(output), ctx.events) == (1, 1, [])
    assert "OWNER_STATE_EXPORT_INVENTORY_UNCONFIRMED" in message and "从备份恢复" in message
    assert "本次未停服、未导回、未安装" in message and "可用空间" not in message
    assert rerun._tree(ctx.home) == before
    _unfrozen(ctx)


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
        assert "暂缓回退" in message and "容量充足" in message and "请先清理" not in message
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
def test_workspace_inventory_unreadable_is_counted_after_stop(switched, monkeypatch, capsys, case):
    ctx = switched
    runtime, local = ctx.subject / "runtime.db", ctx.subject / recovery._DB
    for path in (runtime, local):
        recovery._stop_files(path, case)
    monkeypatch.setattr(batch, "_capacity_statvfs", lambda root: _space())
    # 停服前读不到的工作区清单，停服修复单边日志后再核算；空间够就照常交接，已提交的 WAL 不丢。
    rc, rows = rerun._json(capsys)
    assert rc == 0 and rows[-1]["step"] == "handoff" and ctx.events.count("fast_stop") == 1
    assert all(recovery._tail(path) == "123" for path in (runtime, local))
    recovery._verify(ctx)


def _running_gateway(ctx, patch):
    from dataclasses import replace

    from agent_py_agent.cli import storage_export as cli

    stopped = ctx.result
    own, = stopped.targets
    process = replace(own, pid=own.pid + 1, start_ns=own.start_ns + 1)
    member = cli._ServiceIdentity(process.pid, "synthetic", process.start_ns, 1)
    running = replace(stopped, targets=(own, process))
    ctx.result = running

    def service(args, prefix, action, **kwargs):
        assert prefix == ctx.prefix
        if action == ("gateway", "stop", "--timeout", "10"):
            assert ctx.result == running
            ctx.events.append("fast_stop")
            ctx.result = stopped
        else:
            assert action == ("gateway", "start", "--ready-timeout", "60") and ctx.result == stopped
            ctx.events.append("restart")
            ctx.result = running
        return True

    patch.setattr(cli, "_registered_process",
                  lambda path, kind: member if path.name == "gateway.pid" and ctx.result == running else None)
    patch.setattr(cli, "_service", service)
    patch.setattr(cli, "_live", lambda path: path.name == "gateway.pid" and ctx.result == running)


@pytest.mark.parametrize("case", ["wal_only", "shm_only"])
def test_single_sided_workspace_handoff_reads_latest(switched, monkeypatch, capsys, case):
    from agent_py_agent.agent.io.readonly_sqlite import readonly_sqlite_connection
    from agent_py_agent.agent.local_storage import short_body_export
    from agent_py_agent.tests.test_storage_fast_stop_wal import _prepare

    ctx = switched
    db = ctx.subject / recovery._DB
    _prepare([db], case)
    probes, counted, latest = [], [], []
    estimator, handoff = short_body_export.workspace_capacity, batch.handoff

    def count(root, *args, **kwargs):
        counted.append((root, "fast_stop" in ctx.events))
        return estimator(root, *args, **kwargs)

    def finish(*args):
        with readonly_sqlite_connection(db, stable_wal_snapshot=True, readonly_shm=True) as conn:
            latest.append(conn.execute("SELECT value FROM metadata WHERE key='test_export_tail'").fetchone()[0])
        return handoff(*args)

    monkeypatch.setattr(short_body_export, "workspace_capacity", count)
    monkeypatch.setattr(batch, "_capacity_statvfs", lambda root: probes.append("fast_stop" in ctx.events) or _space())
    monkeypatch.setattr(batch, "handoff", finish)
    rc, rows = rerun._json(capsys)
    assert (rc, rows[-1]["step"], latest) == (0, "handoff", ["latest"])
    assert ctx.events.count("fast_stop") == 1 and probes == [False, True]
    assert {root for root, stopped in counted if not stopped} == set(ctx.roots)
    assert [root for root, stopped in counted if stopped] == [ctx.subject]
    recovery._verify(ctx)


@pytest.mark.parametrize("resource", ["bytes", "inodes", "changed_disk"])
def test_deferred_shortfall_restarts_before_freeze(switched, monkeypatch, capsys, resource):
    from agent_py_agent.tests.test_storage_fast_stop_wal import _prepare

    ctx = switched
    bodies = [recovery._body(root) for root in ctx.roots]
    space = _space()
    space.f_frsize = 1
    space.f_bavail = 4_000_000_000
    monkeypatch.setattr(batch, "_capacity_statvfs", lambda root: space)
    disk, = batch.export_capacity((ctx.home,), pending=False)
    _prepare([ctx.subject / recovery._DB], "wal_only")
    if resource == "inodes":
        space.f_favail = disk.required_files - 1
    elif resource == "bytes":
        space.f_bavail = disk.required_bytes - 1
    _running_gateway(ctx, monkeypatch)
    probes = []

    def probe(root):
        stopped = "fast_stop" in ctx.events
        probes.append(stopped)
        if stopped and resource == "changed_disk":
            space.f_bavail = 0
        return space

    monkeypatch.setattr(batch, "_capacity_statvfs", probe)
    monkeypatch.setattr(batch, "freeze", lambda *a, **kw: pytest.fail("must not freeze"))
    rc, rows = rerun._json(capsys)
    assert probes == [False, True]
    assert [e for e in ctx.events if e in ("fast_stop", "restart")] == ["fast_stop", "restart"]
    last = rows[-1]
    assert (rc, last["code"], last["gateway"], last["pending"]) == (1, "capacity_insufficient", "running", False)
    msg = last["message"]
    assert (f"需要约 {disk.required_bytes / 10**9:.9f}".rstrip("0").rstrip(".") +
            f" GB / {disk.required_files} 个文件") in msg
    assert (f"现有 {space.f_bavail / 10**9:.9f}".rstrip("0").rstrip(".") + f" GB / {space.f_favail} 个") in msg
    assert "本次未导回、未安装。" in msg and "网关正在运行。" in msg and "本次未停服" not in msg
    _unfrozen(ctx)
    assert all(not p.exists() and not p.with_name(p.name + ".lock").exists() for p in bodies)


@pytest.mark.parametrize("failure", ["partial_shortfall", "statvfs"])
def test_deferred_owner_cannot_hide_known_capacity_refusal(switched, monkeypatch, capsys, failure):
    from agent_py_agent.tests.test_storage_fast_stop_wal import _prepare

    ctx = switched
    _prepare([ctx.roots[0] / recovery._DB], "wal_only")
    monkeypatch.setattr(batch, "_capacity_statvfs", _fail if failure == "statvfs" else lambda root: _space(files=11))
    before = rerun._tree(ctx.home)
    rc, rows = rerun._json(capsys)
    last, = rows
    assert (rc, last["code"], ctx.events) == (1, "capacity_insufficient", [])
    assert ("无法核实" if failure == "statvfs" else "11 个") in last["message"]
    assert "本次未停服、未导回、未安装。" in last["message"] and before == rerun._tree(ctx.home)
    _unfrozen(ctx)


@pytest.mark.parametrize("incomplete_runtime", [False, True])
def test_check_lists_deferred_workspaces_without_stop_or_repair(switched, monkeypatch, capsys, incomplete_runtime):
    from agent_py_agent.tests.test_storage_fast_stop_wal import _prepare

    ctx = switched
    paths = [root / recovery._DB for root in ctx.roots[:2]]
    if incomplete_runtime:
        paths.append(ctx.roots[0] / "runtime.db")
    _prepare(paths, "wal_only")
    monkeypatch.setattr(batch, "_capacity_statvfs", lambda root: _space())
    package = ctx.prefix / "inert-older.run"
    package.write_bytes(b"inert")
    before = rerun._tree(ctx.home)
    assert update.cmd_update(SimpleNamespace(package=package, check=True)) == 1
    message = capsys.readouterr().out
    if incomplete_runtime:
        # 运行库也读不到的那一户单列为“暂时读不到”，停服后重算，不计入可确认的工作区。
        assert "有 1 个工作区要停服后才能核实导回容量" in message
        assert "有 1 个用户的数据暂时读不到，停服后会重新核算" in message
    else:
        assert "有 2 个工作区要停服后才能核实导回容量" in message
    assert ("storage_wal_incomplete" if incomplete_runtime else "storage_export_required") in message
    assert not ctx.events and before == rerun._tree(ctx.home)


@pytest.mark.parametrize("permanent", [False, True])
def test_workspace_snapshot_failing_after_a_page_is_counted_once(switched, monkeypatch, capsys, permanent):
    import sqlite3

    from agent_py_agent.agent.local_storage import short_body_export

    ctx = switched
    path = ctx.subject / recovery._DB
    space = _space()
    space.f_frsize, space.f_bavail = 1, 4_000_000_000
    monkeypatch.setattr(batch, "_capacity_statvfs", lambda root: space)
    estimates = batch.export_capacity((ctx.home,), pending=False)
    assert isinstance(estimates, tuple)
    whole, = estimates
    space.f_bavail, space.f_favail = whole.required_bytes, whole.required_files
    original, interrupted = short_body_export._page, []

    def query(conn, after):
        if after is not None and conn.execute("PRAGMA database_list").fetchone()[2] == str(path):
            stopped = "fast_stop" in ctx.events
            if permanent or not stopped:
                interrupted.append(stopped)
                raise sqlite3.OperationalError("synthetic private detail")
        return original(conn, after)

    monkeypatch.setattr(short_body_export, "_page", query)
    # 只取完整数字的原接口仍须报原读错，不能把部分账本作为完整结果返回。
    with pytest.raises(sqlite3.OperationalError):
        batch.export_capacity((ctx.home,), pending=False)
    assert interrupted == [False]
    interrupted.clear()
    rc, rows = rerun._json(capsys)
    if permanent:
        last = rows[-1]
        assert (interrupted, rc, last["reason"], last["code"]) == ([False, True], 1, "export_failed", "OperationalError")
        assert "synthetic" not in last["message"]
        _unfrozen(ctx)
    else:
        # 余额恰好等于完整账本；停前已经读过的第一页不能再扣一次。
        assert (interrupted, rc, rows[-1]["step"]) == ([False], 0, "handoff")
        recovery._verify(ctx)


@pytest.mark.parametrize("confirm_start", [True, False])
def test_lost_poststop_disk_probe_reports_observed_gateway(switched, monkeypatch, capsys, confirm_start):
    from agent_py_agent.cli import storage_export as cli
    from agent_py_agent.tests.test_storage_fast_stop_wal import _prepare

    ctx = switched
    _prepare([ctx.subject / recovery._DB], "wal_only")
    _running_gateway(ctx, monkeypatch)
    live = cli._live

    def observe(path):
        if not confirm_start and "restart" in ctx.events:
            raise OSError("synthetic restart observation failed")
        return live(path)

    def statvfs(root):
        if "fast_stop" in ctx.events:
            raise OSError("synthetic disk observation failed")
        return _space()

    monkeypatch.setattr(cli, "_live", observe)
    monkeypatch.setattr(batch, "_capacity_statvfs", statvfs)
    monkeypatch.setattr(batch, "freeze", lambda *a, **kw: pytest.fail("unknown capacity must not freeze"))
    rc, rows = rerun._json(capsys)
    last = rows[-1]
    assert [e for e in ctx.events if e in ("fast_stop", "restart")] == ["fast_stop", "restart"]
    assert (rc, last["code"], last["pending"]) == (1, "capacity_insufficient", False)
    assert last["gateway"] == ("running" if confirm_start else "unconfirmed")
    message = last["message"]
    assert ("网关正在运行。" if confirm_start else "网关状态未确认。") in message
    assert "无法核实" in message and "需要约" not in message and "本次未停服" not in message and "synthetic" not in message
    _unfrozen(ctx)


def test_output_directory_error_is_not_a_deferred_database_snapshot(switched, monkeypatch, capsys):
    from agent_py_agent.agent.local_storage import short_body_export

    ctx = switched
    monkeypatch.setattr(short_body_export, "_capacity_body", _fail)
    before = rerun._tree(ctx.home)
    rc, rows = rerun._json(capsys)
    assert not ctx.events and before == rerun._tree(ctx.home)
    last, = rows
    assert (rc, last["code"], last["pending"]) == (1, "capacity_insufficient", False)
    assert "无法核实" in last["message"] and "本次未停服、未导回、未安装。" in last["message"]
