"""临时测试户：页大小仅在新生时选；重暖必须晚于提交且不能跳过精确见证。"""
from __future__ import annotations

from contextlib import closing

import pytest

from agent_py_agent.agent.user_space import owner_state as state
from agent_py_agent.tests.test_core_state import KINDS, M, _write_projection
from agent_py_agent.tests.test_owner_state_legacy_modes import _create


def _settings(db):
    return tuple(db.execute("PRAGMA " + key).fetchone()[0]
                 for key in ("page_size", "journal_mode", "synchronous", "locking_mode", "auto_vacuum"))


@pytest.mark.parametrize("kind", KINDS)
def test_new_owner_commit_and_idle(tmp_path, kind, monkeypatch):
    root = _create(tmp_path, kind)
    assert state.activate(root, M, ready=True).changed
    with state._owner(root) as owner:
        with state._state(owner, state._admit(owner)) as (db, _):
            assert _settings(db) == (1024, "wal", 2, "normal", 2)
    assert state.domain_moved(root, M) is True
    before = state._observe_moved(root)
    assert _write_projection(root).ran
    after = state._observe_moved(root)
    assert after is not None and after[:-1] == before[:-1]
    epoch, items = state._MOVED[after]
    assert epoch == state.read_snapshot(root, M)[2]
    assert (M.name, M.layout_version) in items

    def miss(*_):
        pytest.fail("提交后的下一次路由不应再次精确读取")

    monkeypatch.setattr(state, "_moved_epoch", miss)
    files = {p.name: (p.stat().st_size, p.stat().st_mtime_ns) for p in root.glob("owner_state.sqlite3*")}
    assert state.domain_moved(root, M) is True
    assert not _write_projection(root).ran
    assert files == {p.name: (p.stat().st_size, p.stat().st_mtime_ns) for p in root.glob("owner_state.sqlite3*")}


@pytest.mark.parametrize("first", [False, True])
def test_nonempty_legacy_wal_keeps_its_pages(tmp_path, first):
    path = tmp_path.resolve() / "toy.db"
    assert state.ensure_private_sqlite_birth(path)
    with closing(state.open_budgeted_sqlite(path, path.as_uri() + "?mode=rw", uri=True)) as db:
        db.execute("PRAGMA page_size=4096")
        db.execute("PRAGMA auto_vacuum=INCREMENTAL")
        assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        state._init(db, "toy")
        db.commit()
        state._configure(db, first)
        assert _settings(db) == (4096, "wal", 2, "normal", 2)
        assert db.execute("SELECT epoch FROM owner_header").fetchone() == ("toy",)


def test_direct_cold_write_does_not_create_a_hint(tmp_path, monkeypatch):
    root = _create(tmp_path, KINDS[0])
    assert state.activate(root, M, ready=True).changed
    previous, _, epoch = state.read_snapshot(root, M)
    monkeypatch.setattr(state, "_MOVED", {})
    assert state.write_rows(root, M, (state.Row('["unknown"]', 0, b"7"),),
                            expected_epoch=epoch, expected_rev=previous, ready=True) == previous + 1
    assert not state._MOVED
    assert state.domain_moved(root, M) is True


def test_after_commit_busy_defers_only_hint(tmp_path, monkeypatch, caplog):
    root = _create(tmp_path, KINDS[0])
    assert state.activate(root, M, ready=True).changed
    assert state.domain_moved(root, M) is True
    previous, _, epoch = state.read_snapshot(root, M)
    attempts = []

    def busy(home, domain):
        attempts.append(state.read_snapshot(home, domain)[0])
        raise state._ReadBusy()

    with monkeypatch.context() as patch:
        patch.setattr(state, "_moved_epoch", busy)
        assert _write_projection(root).ran
        assert attempts == [previous + 1]
        assert "OWNER_STATE_HINT_DEFERRED" in caplog.text
        assert state._observe_moved(root) not in state._MOVED
    assert state.domain_moved(root, M) is True
    rev, _, confirmed = state.read_snapshot(root, M)
    assert confirmed == epoch and rev == previous + 1
    assert not _write_projection(root).ran
