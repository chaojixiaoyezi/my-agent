"""双户降代与本地清单清理不在同一数据库；正常异常重开不等价于硬停。"""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.local_storage import records, short_body_export, short_body_inventory
from agent_py_agent.agent.local_storage.schema import _read_local_state
from agent_py_agent.agent.user_space import storage_control, storage_handoff
from agent_py_agent.tests import test_short_body_rollback as rollback
from agent_py_agent.tests import test_storage_wiring as wiring


def _db(root):
    return root / "workspace/runtime/workspaces/ws/local_store/local.db"


def _manifest(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                      "AND name='maintenance_short_bodies'").fetchone() is not None


def _assert_closed(root):
    with closing(sqlite3.connect(_db(root).as_uri() + "?mode=ro", uri=True)) as db:
        assert not _manifest(db)
        assert _read_local_state(db, records.SHORT_BODY_CURSOR) is None
        assert _read_local_state(db, short_body_inventory.EXPORT_KEY) is None
        token = _read_local_state(db, short_body_inventory.CLOSED_KEY)
        assert token
        return token


def _bodies(cases):
    stamps = {}
    for _, _, paths, unchanged in cases:
        assert unchanged == {p: rollback._stamp(p) for p in unchanged}
        assert not any(p.exists() for p in paths[6:])
        for path in paths[3:6]:
            assert path.read_bytes() == b"abc" and path.stat().st_nlink == 1
            assert not list(path.parent.glob(".export-local-*"))
            stamps[path] = rollback._stamp(path)
    return stamps


@pytest.mark.parametrize("boundary", [wiring.LOCAL, wiring.USER, "handoff"])
def test_cleanup_is_atomic_and_replay_does_not_publish_twice(tmp_path, monkeypatch, capsys, boundary):
    cases = rollback._home(tmp_path, monkeypatch, stale=True)
    home = tmp_path.resolve() / "data"
    target = home / "owners" / boundary
    argv = ["storage", "export-back", "--all", "--json"]
    observed = []
    write = short_body_export._write_local_state

    def interrupt(db, key, value):
        write(db, key, value)
        if key == short_body_inventory.CLOSED_KEY:
            path = Path(db.execute("PRAGMA database_list").fetchone()[2])
            if path == _db(target):
                # 事务内已删表、撤票、签收，尚未提交。在这个边界抛错后，三项必须一同回滚。
                assert db.in_transaction and not _manifest(db)
                assert _read_local_state(db, records.SHORT_BODY_CURSOR) is None
                assert _read_local_state(db, short_body_inventory.EXPORT_KEY) is None
                assert _read_local_state(db, key) == value
                observed.append(value)
                raise InterruptedError

    def before_handoff(*args):
        observed.append("handoff")
        raise InterruptedError

    with monkeypatch.context() as step:
        if boundary == "handoff":
            step.setattr(storage_handoff, "handoff", before_handoff)
        else:
            step.setattr(short_body_export, "_write_local_state", interrupt)
        assert rollback.main(argv) == 1
    assert len(observed) == 1
    last = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert last["reason"] == ("handoff_failed" if boundary == "handoff" else "restore_failed")
    assert storage_control.pending(home)
    before = _bodies(cases)
    receipts = {}
    for root, prior, _, _ in cases:
        if root == target:
            assert wiring.markers(root) == prior
            with closing(sqlite3.connect(_db(root).as_uri() + "?mode=ro", uri=True)) as db:
                assert db.execute("SELECT count(*) FROM maintenance_short_bodies").fetchone()[0] == 3
                assert json.loads(_read_local_state(db, records.SHORT_BODY_CURSOR))["entries"] == 3
                intent = json.loads(_read_local_state(db, short_body_inventory.EXPORT_KEY))
                assert intent["complete"] and intent["token"] == observed[0]
                assert _read_local_state(db, short_body_inventory.CLOSED_KEY) is None
                receipts[root] = intent["token"]
        elif wiring.markers(root) == prior:
            receipts[root] = _assert_closed(root)
    if boundary == "handoff":
        assert len(receipts) == len(cases)

    assert rollback.main(argv) == 0
    assert not storage_control.pending(home)
    assert before == _bodies(cases)
    for root, prior, _, _ in cases:
        assert wiring.markers(root) == prior
        token = _assert_closed(root)
        if root in receipts:
            assert token == receipts[root]
