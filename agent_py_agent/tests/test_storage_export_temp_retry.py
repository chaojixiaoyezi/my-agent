"""核心暂件的三处合成 I/O 中断。私有两户、真实登记与交接，服务及盘点由替身提供。"""
from __future__ import annotations

import errno
import os
import sqlite3
import subprocess
import sys
import tarfile
from contextlib import closing, contextmanager

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.conversation import decision_reach_counts as decision
from agent_py_agent.agent.user_space import core_state as core
from agent_py_agent.agent.user_space import owner_state as state
from agent_py_agent.agent.user_space import storage_control as control
from agent_py_agent.agent.user_space import storage_export as export
from agent_py_agent.agent.user_space.owner_resolver import (
    ensure_owner_home,
    owner_identity_from_owner_id,
)
from agent_py_agent.tests import test_storage_enabled as enabled
from agent_py_agent.tests import test_storage_export_rerun as rerun
from agent_py_agent.tests import test_storage_wiring as wiring

OWNERS = (wiring.LOCAL, wiring.USER)
SOURCE = core.MAINTENANCE.sources[0].pattern
EXHAUSTED = "OWNER_STATE_EXPORT_TEMP_ATTEMPTS_EXHAUSTED"


def _setup(base, patch):
    core_entry, = (entry for entry in control.ENABLED if entry.domains == core.DOMAINS)
    ctx = wiring.setup_toy(base.resolve(), patch)
    patch.setattr(control, "ENABLED", (core_entry,))
    ctx.original = {}
    for i, owner in enumerate(OWNERS, start=1):
        root = ensure_owner_home(ctx.home, owner_identity_from_owner_id(owner)).home_dir
        enabled._seed(root)
        for domain, value in zip(core.DOMAINS, (
            {"maintenance_epoch": i}, {"after": i},
            {"schema": decision.SCHEMA, "hours": {"3600": {"toy": {"called": i}}}},
        ), strict=True):
            path = root / domain.sources[0].pattern
            json_io.write_private_json_file_atomic(path, value)
            ctx.original[path] = path.read_bytes()
    enabled._finish(ctx.runner)
    assert all(not path.exists() for path in ctx.original)
    return ctx


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    return _setup(tmp_path, monkeypatch)


@contextmanager
def _db(root):
    with closing(sqlite3.connect((root / "owner_state.sqlite3").as_uri() + "?mode=rw", uri=True)) as db, db:
        yield db


def _row(root):
    with _db(root) as db:
        return db.execute("SELECT temp_name,candidate,reappeared FROM export_targets WHERE source=?", (SOURCE,)).fetchone()


def _stamp(path):
    st = path.lstat()
    return (st.st_dev, st.st_ino, st.st_mode, st.st_nlink, st.st_mtime_ns, st.st_ctime_ns, path.read_bytes())


def _temp(root, leaf):
    return (root / SOURCE).with_name(leaf)


def _fail():
    raise OSError(errno.ENOSPC, "injected write failure")


def _stage_error(patch, root, point, seen):
    stage = export._stage

    def inject(owner, ticket, fd, plan, item, token, candidate):
        if owner.path.parent != root or item.name != SOURCE:
            return stage(owner, ticket, fd, plan, item, token, candidate)
        seen.append(candidate.temp)
        with patch.context() as cut:
            if point == "write":
                opener = os.fdopen

                @contextmanager
                def interrupted(*args, **kwargs):
                    with opener(*args, **kwargs) as stream:
                        class Writer:
                            fileno = stream.fileno

                            def write(self, data):
                                stream.write(data[:2])
                                _fail()
                        yield Writer()

                cut.setattr(os, "fdopen", interrupted)
            elif point == "fsync":
                cut.setattr(os, "fsync", lambda _: _fail())
            elif point == "stamp":
                connection = state._state

                @contextmanager
                def interrupted_db(*args, **kwargs):
                    with connection(*args, **kwargs) as (db, empty):
                        class DB:
                            def execute(self, sql, *values):
                                if sql.startswith("UPDATE export_targets SET candidate="):
                                    raise sqlite3.OperationalError("database or disk is full")
                                return db.execute(sql, *values)
                        yield DB(), empty

                cut.setattr(state, "_state", interrupted_db)
            elif point == "before_create":
                raise InterruptedError("after registration, before exclusive create")
            result = stage(owner, ticket, fd, plan, item, token, candidate)
            if point == "registered":
                raise InterruptedError("after stamp commit, before publication")
            return result

    patch.setattr(export, "_stage", inject)


def _cut(ctx, owner, point, patch, capsys):
    root = ctx.home / "owners" / owner
    seen = []
    with patch.context() as sub:
        _stage_error(sub, root, point, seen)
        rc, steps = rerun._json(capsys)
    assert rc == 1 and steps[-1]["pending"] and steps[-1]["step"] == "export", steps[-1]
    assert len(seen) == 1, (seen, steps[-1])
    return root, _temp(root, seen[0]), steps[-1]


def _complete(ctx, capsys, n):
    rc, steps = rerun._json(capsys)
    assert rc == 0 and steps[-1]["step"] == "handoff" and steps[-1]["reason"] == "ok", steps[-1]
    assert not control.pending(ctx.home)
    assert all(path.read_bytes() == raw for path, raw in ctx.original.items())
    phrase = f"上次导回时磁盘写满，留下 {n} 个未登记的暂存件（已保留，未删除）；本次已用新暂存件完成"
    message = steps[-1]["message"]
    if n:
        assert phrase in message.splitlines(), message
    else:
        assert "未登记的暂存件" not in message


@pytest.mark.parametrize("owner", OWNERS)
@pytest.mark.parametrize("point", ["write", "fsync", "stamp"])
def test_retry_preserves_unregistered_file(ctx, monkeypatch, capsys, owner, point):
    root, old, first = _cut(ctx, owner, point, monkeypatch, capsys)
    assert _row(root) == (old.name, None, 0) and first["code"] != EXHAUSTED
    witness = _stamp(old)
    assert old.read_bytes() == (ctx.original[root / SOURCE][:2] if point == "write" else ctx.original[root / SOURCE])
    _complete(ctx, capsys, 1)
    temp, stamp, appeared = _row(root)
    assert temp == old.name + "-1" and stamp and not appeared
    assert _stamp(old) == witness and not _temp(root, temp).exists()


@pytest.mark.parametrize("owner", OWNERS)
def test_attempt_limit_preserves_nine_and_same_frozen_batch(ctx, monkeypatch, capsys, owner):
    kept = {}
    for i in range(9):
        root, path, last = _cut(ctx, owner, "write", monkeypatch, capsys)
        if i == 0:
            first = path.name
            with control.snapshot(ctx.home) as db:
                frozen = control.read(db, "pending")
        assert path.name == (first if not i else first + f"-{i}")
        kept[path] = _stamp(path)
        assert _row(root) == (path.name, None, 0)
        assert (last["code"] == EXHAUSTED) == (i == 8), last
    # 已冻结清单绝不能解冻或另签；所有版本头仍未交还。
    for _ in range(2):
        assert last["code"] == EXHAUSTED
        text = last["message"]
        assert all(word in text for word in ("9", "未删除", "磁盘空间", "同一", "状态输出"))
        assert str(ctx.home) not in text and all(str(p.relative_to(root)) in text for p in kept)
        assert all(_stamp(p) == stamp for p, stamp in kept.items())
        assert sorted(kept) == sorted(path.parent.glob(".export-*"))
        assert all(wiring.markers(ctx.home / "owners" / k)[0] == "3" for k in OWNERS)
        with control.snapshot(ctx.home) as db:
            assert control.read(db, "pending") == frozen and control.read(db, "handoff") is None
        rc, steps = rerun._json(capsys)
        assert rc == 1
        last = steps[-1]


@pytest.mark.parametrize("owner", OWNERS)
@pytest.mark.parametrize("case", ["stamp", "links", "-9", "-01", "-x", "source"])
def test_other_refusals_do_not_rename(ctx, monkeypatch, capsys, owner, case):
    root, old, _ = _cut(ctx, owner, "registered" if case == "stamp" else "write", monkeypatch, capsys)
    if case == "stamp":
        old.write_bytes(b"changed fixture")
    elif case == "links":
        old.with_name("fixture-second-link").hardlink_to(old)
    elif case == "source":
        final = root / SOURCE
        final.touch(mode=0o600)
        final.write_bytes(b"{}\n")
    else:
        with _db(root) as db:
            db.execute("UPDATE export_targets SET temp_name=? WHERE source=?", (old.name + case, SOURCE))
    row, witness = _row(root), _stamp(old)
    rc, steps = rerun._json(capsys)
    allowed = ("OWNER_STATE_EXPORT_TARGET_REAPPEARED", "OWNER_STATE_EXPORT_SOURCE_CHANGED") if case == "source" else (
        "OWNER_STATE_EXPORT_TEMP_UNVERIFIED",)
    assert rc == 1 and steps[-1]["code"] in allowed, steps[-1]
    assert _row(root) == row and _stamp(old) == witness
    assert list(old.parent.glob(".export-*")) == [old] and control.pending(ctx.home)


@pytest.mark.parametrize("owner", OWNERS)
def test_interruption_after_name_commit_before_birth(ctx, monkeypatch, capsys, owner):
    root, old, _ = _cut(ctx, owner, "write", monkeypatch, capsys)
    witness = _stamp(old)
    _, new, _ = _cut(ctx, owner, "before_create", monkeypatch, capsys)
    assert new.name == old.name + "-1" and not new.exists()
    assert _row(root) == (new.name, None, 0)
    _complete(ctx, capsys, 1)
    assert _stamp(old) == witness and _row(root)[0] == new.name


@pytest.mark.parametrize("owner", OWNERS)
def test_resume_registered_zero_without_switch(ctx, monkeypatch, capsys, owner):
    root, original, _ = _cut(ctx, owner, "registered", monkeypatch, capsys)
    row, inode = _row(root), original.lstat().st_ino
    assert row[0] == original.name and row[1] and row[2] == 0
    _complete(ctx, capsys, 0)
    assert _row(root) == row and not original.exists() and (root / SOURCE).lstat().st_ino == inode


def test_both_owners_and_old_readers(ctx, tmp_path, monkeypatch, capsys):
    # 每户两次故障。第一户完成换件后第二户仍能拒绝；最后一次仅报本批累计 4 件。
    kept = {}
    for owner in OWNERS:
        for _ in range(2):
            root, path, _ = _cut(ctx, owner, "write", monkeypatch, capsys)
            kept[path] = _stamp(path)
        assert path.name.endswith("-1")
    _complete(ctx, capsys, 4)

    # 同时覆盖根、data、data/decision 三处；不是只证明某一个旧 JSON 读取函数。
    for owner in OWNERS:
        root = ctx.home / "owners" / owner
        for directory in (root, root / "data/decision"):
            for suffix in ("", "-1"):
                p = directory / (".export-" + "a" * 64 + suffix)
                p.write_bytes(b"not JSON or SQLite")
                kept[p] = _stamp(p)
    _read_with_1208(tmp_path, ctx.home)
    assert len(kept) == 12 and all(_stamp(p) == snapshot for p, snapshot in kept.items())


def _read_with_1208(tmp, home):
    # 发布历史不可用的浅克隆只跳过旧版读回，不把当前代码当成旧版读者。
    rev = "155d6e71a"
    if subprocess.run(["git", "cat-file", "-e", rev + "^{commit}"], capture_output=True).returncode:
        pytest.skip("20261208.1 源码未保留")
    archive, tree = tmp / "reader.tar", tmp / "reader"
    with archive.open("wb") as dest:
        subprocess.run(["git", "archive", rev, "agent_py_agent/__init__.py", "agent_py_agent/agent",
                        "agent_py_agent/config"], stdout=dest, check=True)
    with tarfile.open(archive) as src:
        src.extractall(tree, filter="data")
    check = """
import sys
from pathlib import Path
from types import SimpleNamespace
from agent_py_agent.agent.conversation import decision_reach_counts as reach
from agent_py_agent.agent.memory_store.retention_scan_budget import load_scan_cursor
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.schema import runtime_db_path
from agent_py_agent.agent.user_space import owner_maintenance as maintenance
assert Path(maintenance.__file__).resolve().is_relative_to(Path.cwd())
for i, arg in enumerate(sys.argv[1:], 1):
    root = Path(arg)
    data = root / 'data'
    assert maintenance._read_fts_maintenance_state(maintenance._maintenance_state_path(root)) == {'maintenance_epoch': i}
    assert load_scan_cursor(SimpleNamespace(owner_data_dir=data)) == {'after': i}
    assert reach._read_hours(data / 'decision/reach_counts.json') == {3600: {'toy': {'called': i}}}
    with RuntimeRepository(runtime_db_path(root), read_only=True).transaction() as db:
        assert db.execute("SELECT value FROM metadata WHERE key='schema_generation'").fetchone()[0] == '1'
"""
    args = [sys.executable, "-B", "-X", "gil=0", "-c", check, *(str(home / "owners" / key) for key in OWNERS)]
    result = subprocess.run(args, cwd=tree, env={**os.environ, "PYTHONPATH": str(tree)}, capture_output=True,
                            text=True, timeout=120)
    assert result.returncode == 0, result.stderr


def test_stale_registration_refuses_before_creating_another_file(ctx, monkeypatch, capsys):
    root, old, _ = _cut(ctx, wiring.USER, "write", monkeypatch, capsys)
    witness = _stamp(old)
    # 仅模拟别的事务已先登记：本次条件更新没有更新任何一行。
    with _db(root) as db:
        db.execute("""CREATE TRIGGER already_changed BEFORE UPDATE OF temp_name ON export_targets
                      BEGIN SELECT RAISE(IGNORE); END""")
    rc, steps = rerun._json(capsys)
    assert rc == 1 and steps[-1]["code"] == "OWNER_STATE_EXPORT_MANIFEST_CHANGED", steps[-1]
    assert _row(root) == (old.name, None, 0)
    assert list(old.parent.glob(".export-*")) == [old] and _stamp(old) == witness


def test_exclusive_birth_leaves_a_preexisting_new_leaf_alone(ctx, monkeypatch, capsys):
    root, old, _ = _cut(ctx, wiring.LOCAL, "write", monkeypatch, capsys)
    occupied = old.with_name(old.name + "-1")
    occupied.touch(mode=0o600)
    occupied.write_bytes(b"not this export")
    kept = {p: _stamp(p) for p in (old, occupied)}
    rc, steps = rerun._json(capsys)
    assert rc == 1 and steps[-1]["code"] == "FileExistsError", steps[-1]
    assert _row(root) == (occupied.name, None, 0)
    _complete(ctx, capsys, 2)
    assert all(_stamp(p) == witness for p, witness in kept.items())
    assert _row(root)[0] == old.name + "-2"
