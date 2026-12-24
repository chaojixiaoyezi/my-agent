"""停服和安装均记调用；真实注册的三户只使用 pytest 各自的合成根。"""
from __future__ import annotations

KEPT_VIEW = False

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import installation_maintenance as install
from agent_py_agent.agent.io import readonly_sqlite
from agent_py_agent.agent.local_storage import LocalStore, short_body_inventory
from agent_py_agent.agent.user_space import local_store_short_body as bodies
from agent_py_agent.agent.user_space import owner_state as state
from agent_py_agent.agent.user_space import storage_activation as activation
from agent_py_agent.agent.user_space import storage_control as control
from agent_py_agent.agent.user_space import storage_export as export
from agent_py_agent.agent.user_space import storage_handoff as batch
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home
from agent_py_agent.agent.user_space.storage_migration import foreground_activity
from agent_py_agent.cli import update
from agent_py_agent.tests import test_short_body_rollback as rollback
from agent_py_agent.tests import test_storage_enabled as enabled
from agent_py_agent.tests import test_storage_export_rerun as rerun
from agent_py_agent.tests import test_storage_wiring as wiring

_DB = "workspace/runtime/workspaces/ws/local_store/local.db"
_ONE_SIDED = ("wal_only", "shm_only")


def _write(store, text):
    return enabled._legacy_short_body(
        store, store.upsert_record(source_type="memory", source_id="example", title="测试", content=text)
    )[0]


def _three(base, patch):
    entries = control.ENABLED
    ctx = wiring.setup_toy(base.resolve(), patch)
    patch.setattr(control, "ENABLED", entries)
    assert control.domains() == (*enabled.core.DOMAINS, enabled.SHORT)
    patch.setattr(bodies, "discover_runtime_processes", lambda *a, **kw: ctx.result)
    ctx.roots = [ensure_my_agent_home(ctx.home).owner_home_dir]
    for name in ("first", "second"):
        ctx.roots.append(ensure_owner_home(ctx.home, OwnerIdentity.provider_user("feishu", name)).home_dir)
    for root in ctx.roots:
        enabled._seed(root)
        _write(LocalStore(root / _DB), "原文")
    ctx.subject = ctx.roots[-1]
    ctx.owner = ctx.subject.relative_to(ctx.home / "owners").as_posix()
    return ctx


def _advance(ctx, patch, *, pause=False):
    # 只让首轮现件满足时间条件，下一轮按实际写入时间判定前台改写为近期。
    later, retire = datetime.now(UTC) + timedelta(days=8), bodies.retire_owner_short_bodies
    publish, pauses = bodies._publish_pending, []

    def checkpoint(page, pending):
        publish(page, pending)
        if page.store.db_path == ctx.subject / _DB:
            pauses.append(pending[0])
            with foreground_activity():
                pass

    with patch.context() as step:
        step.setattr(bodies, "retire_owner_short_bodies", lambda root, store, *, now: retire(root, store, now=later))
        if pause:
            step.setattr(bodies, "_publish_pending", checkpoint)
        for _ in range(64):
            ctx.runner.tick()
            if pauses or ctx.runner.idle:
                break
    assert pauses == ([1] if pause else [])
    assert all(wiring.markers(root)[0] == "3" for root in ctx.roots)
    if not pause:
        assert ctx.runner.idle
        for root in ctx.roots:
            assert not _body(root).exists()
    ctx.events.clear()


def _body(root):
    store = LocalStore(root / _DB)
    return store._content_file(store.make_record_id("memory", "example"))


def _verify(ctx, text="原文"):
    for root in ctx.roots:
        assert wiring.markers(root)[0] == "1"
        for domain in enabled.core.DOMAINS:
            assert json.loads((root / domain.sources[0].pattern).read_bytes()) == {"example": "来源"}
        assert _body(root).read_text() == (text if root == ctx.subject else "原文")


def _commit(path, stack):
    db = stack.enter_context(closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)))
    assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    db.execute("PRAGMA wal_autocheckpoint=0")
    table = "control" if path.name == "storage-control.sqlite3" else "metadata"
    db.execute(f"INSERT INTO {table}(key,value) VALUES('tail', '123')")
    db.commit()
    return db


def _stop_files(path, case):
    from contextlib import ExitStack

    with ExitStack() as stack:
        db = _commit(path, stack)
        if case != "clean":
            db.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
        if case == "shm_only":
            assert db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone() == (0, 0, 0)
    wal, shm = (Path(str(path) + ext) for ext in ("-wal", "-shm"))
    if case == "wal_only":
        shm.unlink()
    if case == "shm_only":
        assert wal.stat().st_size == 0
        wal.unlink()
    if case == "empty_shm":
        shm.write_bytes(b"")
    assert wal.exists() == (case not in ("clean", "shm_only"))
    assert shm.exists() == (case not in ("clean", "wal_only"))
    if wal.exists():
        assert wal.stat().st_size > 32
    if shm.exists():
        assert (shm.stat().st_size == 0) == (case == "empty_shm")


def _tail(path):
    table = "control" if path.name == "storage-control.sqlite3" else "metadata"
    with readonly_sqlite.readonly_sqlite_connection(
        path, stable_wal_snapshot=True, readonly_shm=True, require_private_directory=False,
    ) as db:
        return db.execute(f"SELECT value FROM {table} WHERE key='tail'").fetchone()[0]


def _check_recovery(ctx, patch, capsys, paths, case):
    # 只记录围栏内的预恢复，和后面原流程的写入、清单复核分开计算。
    recover, connection = batch.recover_stopped_wal, readonly_sqlite.readonly_sqlite_connection
    observed, opened = [], []

    def observe(path, **options):
        if not options.get("stable_wal_snapshot"):
            opened.append(path)
        return connection(path, **options)

    def handle(*args):
        before = rerun._tree(ctx.home)
        with patch.context() as step:
            step.setattr(readonly_sqlite, "readonly_sqlite_connection", observe)
            recover(*args)
        after = rerun._tree(ctx.home)
        changed = {key for key in before.keys() | after.keys() if before.get(key) != after.get(key)}
        observed.append({key for key in changed if not (ctx.home / key).is_dir()})
        assert all(_tail(path) == "123" for path in paths)

    patch.setattr(batch, "recover_stopped_wal", handle)
    rc, first = rerun._json(capsys)
    snapshot = rerun._tree(ctx.home)
    retry, second = rerun._json(capsys)
    assert (rc, first[-1]["reason"], retry, second[-1]["reason"]) == (0, "ok", 0, "handed_off")
    assert second[-1]["owners"] == 3 and rerun._tree(ctx.home) == snapshot
    assert opened == (paths if case in _ONE_SIDED else [])
    allowed = {Path(str(path.relative_to(ctx.home)) + suffix) for path in opened for suffix in ("-wal", "-shm")}
    assert observed[0] <= allowed and not observed[1]
    assert all(_tail(path) == "123" for path in paths)
    _verify(ctx)


@pytest.mark.parametrize("case", ["clean", "paired", *_ONE_SIDED, "empty_shm"])
def test_first_export_and_receipt(tmp_path, monkeypatch, capsys, case):
    ctx = _three(tmp_path, monkeypatch)
    _advance(ctx, monkeypatch)
    paths = [control._path(ctx.home), ctx.subject / "runtime.db"]
    for path in paths:
        _stop_files(path, case)
    _check_recovery(ctx, monkeypatch, capsys, paths, case)


@pytest.mark.parametrize("case", _ONE_SIDED)
@pytest.mark.parametrize("via", ["retry", "update", "ledger_update"])
def test_after_handoff(tmp_path, monkeypatch, capsys, case, via):
    ctx = _three(tmp_path, monkeypatch)
    _advance(ctx, monkeypatch)
    assert rerun._json(capsys)[0] == 0
    path = control._path(ctx.home) if via == "ledger_update" else ctx.subject / "runtime.db"
    _stop_files(path, case)
    ctx.events.clear()
    if via == "retry":
        rc, result = rerun._json(capsys)
        assert (rc, result[-1]["reason"]) == (0, "handed_off")
    else:
        package = ctx.prefix / "inert.run"
        package.write_bytes(b"inert")

        class Ready(Exception):
            pass

        def handoff(program, argv):
            assert (program, argv) == ("bash", ["bash", str(package), "--update", "--prefix", str(ctx.prefix)])
            ctx.events.append("ready")
            raise Ready

        monkeypatch.setattr(install.os, "execvp", handoff)
        before = rerun._tree(ctx.home)
        assert update.cmd_update(SimpleNamespace(package=package, check=True)) == 1
        assert "storage_wal_incomplete" in capsys.readouterr().out
        assert not ctx.events and rerun._tree(ctx.home) == before
        with pytest.raises(Ready):
            update.cmd_update(SimpleNamespace(package=package, check=False))
        assert ctx.events[-1] == "ready" and ctx.events.count("fast_stop") == 1
        assert update._check_package_storage(ctx.prefix) == "ready"
    assert _tail(path) == "123"
    _verify(ctx)


def _rescan(ctx):
    # 用全新的维护控制器重读持久断点，不能依赖上轮的内存标记。
    runner = activation.Activation(ctx.home)
    runner.notify(ctx.owner)
    for _ in range(36):
        runner.tick()
        code = control.status(ctx.home, owner=ctx.owner)["domains"][enabled.SHORT.name]["reason"]
        if code in ("LOCAL_STORE_ACTIVATION_HELD", "ready"):
            return code
    pytest.fail(code)


def _rewrite(ctx, case):
    store = LocalStore(ctx.subject / _DB)
    assert not getattr(store, "_short_body_ticket", None)
    cursor = rollback._cursor(store)
    rid, key = cursor["pending"][:2]
    assert rid == 1
    with store._connection() as db:
        saved_cursor = short_body_inventory._read_local_state(db, short_body_inventory.SHORT_BODY_CURSOR)
        saved_msb = db.execute("SELECT rid, version, present FROM maintenance_short_bodies WHERE rid=?", (rid,)).fetchone()
    if case == "reuse":
        assert store.delete_record(key)
    item = _write(store, "原文" if case == "same" else "新文")
    assert item.id == key
    with store._connection() as db:
        assert db.execute("SELECT rowid FROM records WHERE id=?", (key,)).fetchone()[0] == rid
        # fc-117 后无票据写入也会同步刷新 maintenance_short_bodies 并清空 pending；
        # 恢复这两项以精确模拟旧版无票据写者在退役暂停期间改写外置短正文。
        if saved_cursor is not None:
            short_body_inventory._write_local_state(db, short_body_inventory.SHORT_BODY_CURSOR, saved_cursor)
        if saved_msb is None:
            db.execute("DELETE FROM maintenance_short_bodies WHERE rid=?", (rid,))
        else:
            db.execute("INSERT OR REPLACE INTO maintenance_short_bodies(rid, version, present) VALUES (?, ?, ?)",
                       tuple(saved_msb))
        db.commit()
    return store._content_file(item.id), item.content


def _check_rewrite(ctx, capsys, case, *, resume, missing):
    body, text = _rewrite(ctx, case)
    stamp = rollback._stamp(body)
    codes = [_rescan(ctx), _rescan(ctx)] if resume else []
    if missing:
        body.unlink()
    rc, result = rerun._json(capsys)
    reasons = [item["reason"] for item in result]
    assert (codes, rc) == (["ready", "ready"] if resume else [], int(missing)), reasons
    if missing:
        assert not body.exists() and control.pending(ctx.home)
        assert result[-1]["code"] == "LOCAL_STORE_EXPORT_INVENTORY_CHANGED"
        assert result[-1]["pending"] is True and result[-1]["gateway"] == "stopped"
    else:
        assert result[2]["short_bodies"]["skipped"] == {"reexternalized": 1}
        assert rollback._stamp(body) == stamp
        _verify(ctx, text)


@pytest.mark.parametrize("case", ["new", "same", "reuse"])
@pytest.mark.parametrize("resume", [False, True])
@pytest.mark.parametrize("missing", [False, True])
def test_pending_overtaken(tmp_path, monkeypatch, capsys, case, resume, missing):
    ctx = _three(tmp_path, monkeypatch)
    _advance(ctx, monkeypatch, pause=True)
    _check_rewrite(ctx, capsys, case, resume=resume, missing=missing)


@pytest.mark.parametrize("legacy", [False, True])
def test_pending_repeated_then_legitimately_retired(tmp_path, monkeypatch, capsys, legacy):
    ctx = _three(tmp_path, monkeypatch)
    _advance(ctx, monkeypatch, pause=True)
    body, text = _rewrite(ctx, "new")
    store = LocalStore(ctx.subject / _DB)
    cursor = rollback._cursor(store)
    if legacy:
        cursor.pop("pending_version", None)
    with store._connection() as db:
        db.execute("BEGIN IMMEDIATE")
        stamps = []
        for _ in range(3):
            short_body_inventory.track_pending(db, cursor)
            stamp, = db.execute("SELECT version FROM maintenance_short_bodies").fetchone()
            stamps.append(stamp)
            assert cursor["entries"] == 1
        assert len(set(stamps)) == 1
        db.rollback()
    _advance(ctx, monkeypatch)
    assert not body.exists()
    assert rerun._json(capsys)[0] == 0
    _verify(ctx, text)


@pytest.mark.parametrize(("failure", "code", "gateway", "pending"), [
    ("stop", "RuntimeError", "unconfirmed", False),
    ("discover", "RuntimeError", "stopped", False),
    ("before", "OWNER_STATE_EXPORT_INVENTORY_UNCONFIRMED", "stopped", False),
    ("after", "InterruptedError", "stopped", True),
    ("restore", "InterruptedError", "stopped", True),
    ("handoff", "InterruptedError", "stopped", True),
])
def test_refusal_reports_state_without_restarting(tmp_path, monkeypatch, capsys, failure, code, gateway, pending):
    ctx = wiring.setup_toy(tmp_path.resolve(), monkeypatch)
    wiring.seed(ctx.home, wiring.LOCAL, None)
    wiring.finish(ctx)
    ctx.events.clear()

    def interrupted(*args, **kwargs):
        if failure == "before":
            raise state.OwnerStateError(code)
        raise InterruptedError("synthetic detail")

    if failure == "stop":
        ctx.stop = 1
    elif failure == "discover":
        ctx.stopped_result = wiring.fence.FenceResult("inventory_gap")
    else:
        module, method = {
            "before": (batch, "freeze"), "after": (export, "_prepare"),
            "restore": (export, "restore_storage_generation"), "handoff": (batch, "handoff"),
        }[failure]
        monkeypatch.setattr(module, method, interrupted)
    rc, result = rerun._json(capsys)
    last = result[-1]
    assert rc == 1 and ctx.events.count("fast_stop") == 1
    assert (last["code"], last["gateway"], last["pending"]) == (code, gateway, pending)
    assert pending == control.pending(ctx.home)
    assert code in last["message"] and "下次导回会" not in last["message"]
    assert "synthetic detail" not in last["message"] and "当前版本" in last["message"]
