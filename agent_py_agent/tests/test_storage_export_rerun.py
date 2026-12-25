"""交接后的重试只报告历史回执；命令既不能续写，也不能替旧运行时担保正文。"""
from __future__ import annotations

KEPT_VIEW = False

import hashlib
import json
import sqlite3
import stat
from contextlib import contextmanager
from pathlib import Path

import pytest

from agent_py_agent.agent.runtime_db.recovery_guard import retire_parked_runtime_connections
from agent_py_agent.agent.user_space import storage_control as control
from agent_py_agent.agent.user_space import storage_handoff
from agent_py_agent.cli import storage_export
from agent_py_agent.tests import test_storage_wiring as wiring

_CMD = ["storage", "export-back", "--all"]


@pytest.fixture
def store(tmp_path, monkeypatch):
    for module in (control, storage_handoff, storage_export, wiring):
        assert Path(module.__file__).resolve().is_relative_to(Path.cwd())
    ctx = wiring.setup_toy(tmp_path.resolve(), monkeypatch)
    wiring.seed(ctx.home, wiring.LOCAL, None)
    wiring.seed(ctx.home, wiring.USER, "2")
    for owner in (wiring.LOCAL, wiring.USER):
        retire_parked_runtime_connections(ctx.home / "owners" / owner / "runtime.db")
    return ctx


def _tree(home):
    result = {}
    for path in (home, *home.rglob("*")):
        info = path.lstat()
        assert stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)
        digest = hashlib.sha256(path.read_bytes()).digest() if stat.S_ISREG(info.st_mode) else None
        if path.name.endswith(("-wal", "-shm")):
            result[path.relative_to(home)] = (info.st_size, digest)
        else:
            result[path.relative_to(home)] = (info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns,
                                              info.st_nlink, info.st_mode, digest)
    return result


def _json(capsys):
    rc = wiring.main([*_CMD, "--json"])
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    return rc, lines


def _complete(store, capsys):
    wiring.finish(store)
    rc, steps = _json(capsys)
    assert rc == 0 and [row["step"] for row in steps] == wiring.STEPS
    with control.snapshot(store.home) as db:
        assert not control.has_pending(db)
        receipt = control.read(db, "handoff")
    assert receipt["owners"] == 2 and receipt["at"] > 0 and len(receipt["batch"]) == 64
    return receipt


@pytest.mark.parametrize("completed", [False, True])
def test_empty_export_is_read_only(store, capsys, completed):
    if completed:
        receipt = _complete(store, capsys)
        # 旧运行时接管后的正常新写，不能用旧证据回填。
        (store.home / "owners" / wiring.LOCAL / "toy.json").write_text('{"item":"new"}')
    expected = "handed_off" if completed else "nothing_to_export"
    before = _tree(store.home)
    rc, steps = _json(capsys)
    last = steps[-1]
    assert (rc, last["reason"]) == (0, expected)
    assert _tree(store.home) == before
    assert [row["step"] for row in steps] == wiring.STEPS
    notice = "无需重复导回" if completed else "没有待导回的用户。"
    assert notice in last["message"] and "short_bodies" not in steps[2]
    if completed:
        assert {k: last[k] for k in receipt} == receipt
    else:
        assert not {"owners", "at", "batch"}.intersection(last)
    assert wiring.main(_CMD) == 0
    text = capsys.readouterr().out.splitlines()[-1]
    assert expected in text and notice in text
    if completed:
        assert all(str(value) in text for value in receipt.values())
    assert _tree(store.home) == before


@pytest.mark.parametrize("raised", [False, True])
def test_unmatched_pending_still_refused(store, capsys, raised):
    if raised:
        wiring.finish(store)
    else:
        _complete(store, capsys)
    # 指向已不在清单里的旧批次。即使另有历史回执，也不能假装没有待办。
    key = str(store.home / "owners/local/previous/runtime.db")
    with control.ledger(store.home) as db, db:
        control.write(db, "pending", {"roots": [str(store.home)], "owners": [{"key": key}]})
    rc, steps = _json(capsys)
    assert (rc, steps[-1]["reason"]) == (1, "export_failed")
    assert control.pending(store.home)


@pytest.mark.parametrize("bad", [None, {}, {"owners": True}, {"batch": "incomplete"}, {"at": 0}])
def test_invalid_history_is_not_a_receipt(store, capsys, bad):
    receipt = _complete(store, capsys)
    with control.ledger(store.home) as db, db:
        control.write(db, "handoff", dict(receipt, **bad) if bad else bad)
    rc, steps = _json(capsys)
    assert (rc, steps[-1]["reason"]) == (1, "export_failed")
    assert "batch" not in steps[-1]


def test_completed_still_requires_a_ready_fence(store, capsys):
    _complete(store, capsys)
    store.result = wiring.fence.FenceResult("inventory_gap")
    before = _tree(store.home)
    rc, steps = _json(capsys)
    assert (rc, steps[-1]["reason"]) == (1, "discover_failed")
    assert _tree(store.home) == before


@pytest.mark.skipif(not hasattr(sqlite3, "SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE"), reason="需要保留已提交的 WAL")
def test_handoff_visible_only_in_wal(store, monkeypatch, capsys):
    wiring.finish(store)
    ledger = control.ledger
    path = control._path(store.home)
    main = path.read_bytes()

    @contextmanager
    def keep_wal(home):
        with ledger(home) as db:
            db.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
            yield db

    # 保留产品写入的真实交接结果在 WAL 里；主件里只有此前的激活进度。
    with monkeypatch.context() as patch:
        patch.setattr(control, "ledger", keep_wal)
        rc, steps = _json(capsys)
        assert rc == 0 and steps[-1]["reason"] == "ok"
    assert path.read_bytes() == main and path.with_name(path.name + "-wal").stat().st_size > 32
    before = _tree(store.home)
    rc, steps = _json(capsys)
    assert (rc, steps[-1]["reason"]) == (0, "handed_off")
    assert steps[-1]["owners"] == 2 and len(steps[-1]["batch"]) == 64
    assert _tree(store.home) == before


def test_noop_rechecks_fence_after_inventory(store, monkeypatch, capsys):
    _complete(store, capsys)
    freeze = storage_handoff.freeze

    def changed(roots):
        result = freeze(roots)
        store.result = wiring.fence.FenceResult("inventory_gap")
        return result

    monkeypatch.setattr(storage_handoff, "freeze", changed)
    before = _tree(store.home)
    rc, steps = _json(capsys)
    assert (rc, steps[-1]["reason"]) == (1, "export_failed")
    assert _tree(store.home) == before


def test_second_root_pending_is_not_a_completed_install(store, capsys):
    _complete(store, capsys)
    other = store.prefix / "custom"
    other.mkdir()
    config = store.home / "config/agent_config.yaml"
    config.parent.mkdir(exist_ok=True)
    config.write_text(f'my_agent_home: "{other}"\n')
    with control.ledger(other) as db, db:
        control.write(db, "pending", {"roots": [str(other)], "owners": []})
    before = _tree(store.prefix)
    rc, steps = _json(capsys)
    assert (rc, steps[-1]["reason"]) == (1, "export_failed")
    assert _tree(store.prefix) == before
