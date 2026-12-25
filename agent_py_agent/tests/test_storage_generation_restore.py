"""Purely synthetic owner homes. No installer or launcher is run."""

from __future__ import annotations

import sqlite3
from contextlib import closing, contextmanager
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import installation_maintenance
from agent_py_agent.agent.contracts.optimization_contracts import StoreSchemaNewerError
from agent_py_agent.agent.runtime_db import offline_generation_adoption as adoption
from agent_py_agent.agent.runtime_db import schema
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.storage_generation import (
    raise_storage_generation,
    restore_storage_generation,
)
from agent_py_agent.cli import update

_OWNERS = ("owners/local/main", "owners/providers/feishu/users/synthetic")


@pytest.fixture(autouse=True)
def _packages_are_empty_shells(monkeypatch):
    from agent_py_agent.tests.test_storage_wiring import take_shells_for_older_packages

    take_shells_for_older_packages(monkeypatch)


def _seed(db, generation, markers=False):
    repo = RuntimeRepository(db)
    with repo.transaction() as conn:
        conn.execute("INSERT INTO metadata VALUES ('other', 'keep')")
        if generation is not None:
            conn.execute("INSERT INTO metadata VALUES ('schema_generation', ?)", (generation,))
        if markers:
            conn.executemany("INSERT INTO metadata VALUES (?, ?)", (
                (schema.TOOL_RESULT_BLOB_GENERATION_OWNER_KEY, schema.TOOL_RESULT_BLOB_GENERATION_OWNER),
                (schema.TOOL_RESULT_BLOB_PRIOR_GENERATION_KEY, "absent"),
            ))
    return _metadata(db)


def _metadata(db):
    with closing(sqlite3.connect(db)) as conn:
        return dict(conn.execute("SELECT key, value FROM metadata"))


@pytest.mark.parametrize("owner", _OWNERS)
@pytest.mark.parametrize("generation", [None, "1", "2"])
@pytest.mark.parametrize("markers", [False, True])
def test_exact_round_trip_and_replay(tmp_path, generation, markers, owner):
    db = tmp_path / owner / "runtime.db"
    before = _seed(db, generation, markers)
    assert raise_storage_generation(db)
    switched = _metadata(db)
    assert switched["schema_generation"] == "3"
    assert not raise_storage_generation(db)
    assert _metadata(db) == switched
    # 即使新布局期间标记被重新发布，也只能恢复本库最初的值或缺失状态。
    with RuntimeRepository(db).transaction() as conn:
        conn.execute("DELETE FROM metadata WHERE key=?", (schema.TOOL_RESULT_BLOB_GENERATION_OWNER_KEY,))
        conn.execute("INSERT OR REPLACE INTO metadata VALUES (?, ?)", (schema.TOOL_RESULT_BLOB_PRIOR_GENERATION_KEY, "1"))
    assert restore_storage_generation(db)
    assert _metadata(db) == before
    assert not restore_storage_generation(db)
    assert _metadata(db) == before


@pytest.mark.parametrize("restore", [False, True])
def test_abort_immediately_before_commit_leaves_no_half_transition(tmp_path, monkeypatch, restore):
    db = tmp_path / "runtime.db"
    _seed(db, "1")
    if restore:
        raise_storage_generation(db)
    before = _metadata(db)
    original = RuntimeRepository.transaction

    @contextmanager
    def interrupted(repo):
        with original(repo) as conn:
            yield conn
            assert conn.in_transaction
            assert dict(conn.execute("SELECT key, value FROM metadata")) != before
            raise InterruptedError("before commit")

    monkeypatch.setattr(RuntimeRepository, "transaction", interrupted)
    with pytest.raises(InterruptedError):
        (restore_storage_generation if restore else raise_storage_generation)(db)
    assert _metadata(db) == before


def test_no_guessed_downgrade_from_orphaned_generation_three(tmp_path):
    db = tmp_path / "runtime.db"
    before = _seed(db, "3")
    for transition in (restore_storage_generation, raise_storage_generation):
        with pytest.raises(ValueError, match="STORAGE_FENCE_MISSING_PRIOR"):
            transition(db)
        assert _metadata(db) == before
    with closing(sqlite3.connect(db)) as conn, pytest.raises(StoreSchemaNewerError):
        adoption._read_adoption_generation(conn)


def test_restore_does_not_lower_a_database_still_requiring_blob_export(tmp_path, monkeypatch):
    from agent_py_agent.agent.runtime_db import storage_generation

    db = tmp_path / "runtime.db"
    _seed(db, None)
    raise_storage_generation(db)
    before = _metadata(db)
    monkeypatch.setattr(storage_generation, "has_live_tool_result_blobs", lambda conn: True)
    with pytest.raises(RuntimeError, match="STORAGE_FENCE_EXPORT_REQUIRED"):
        restore_storage_generation(db)
    assert _metadata(db) == before


@pytest.mark.parametrize("selected", [*_OWNERS, "."])
def test_package_refused_before_exec_even_with_another_unactivated_owner(tmp_path, selected, monkeypatch, capsys):
    prefix = tmp_path / "install"
    root = prefix / "data"
    db = root / selected / "runtime.db"
    for owner in dict.fromkeys((*_OWNERS, selected)):
        _seed(root / owner / "runtime.db", "2", True)
    assert update._check_package_storage(prefix) == "ready"
    assert raise_storage_generation(db)
    before = _metadata(db)
    package = tmp_path / "old.run"
    package.write_text("synthetic nonexecutable")
    monkeypatch.setattr(installation_maintenance, "_private_release_marker", lambda: (prefix, True))
    monkeypatch.setattr(installation_maintenance.os, "execvp", lambda *args: pytest.fail("unexpected handoff"))
    assert update.cmd_update(SimpleNamespace(package=package)) == 1
    text = capsys.readouterr().out
    assert "使用已安装新版的固定入口" in text and "不要直接运行旧包" in text
    assert before == _metadata(db)
    assert restore_storage_generation(db)
    assert update._check_package_storage(prefix) == "ready"


def test_custom_data_root_is_checked_alongside_default(tmp_path):
    prefix = tmp_path / "install"
    root = tmp_path / "custom"
    config = prefix / "data/config/agent_config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text(f"my_agent_home: {root}\n")
    _seed(prefix / "data" / _OWNERS[0] / "runtime.db", "2")
    _seed(root / _OWNERS[1] / "runtime.db", "3")
    assert update._check_package_storage(prefix) == "storage_export_required"


@pytest.mark.parametrize("generation", ["4", "not-a-number"])
def test_unverified_storage_never_returns_ready(tmp_path, generation):
    _seed(tmp_path / "runtime.db", generation)
    assert adoption.check_update_storage([tmp_path]) == "storage_inventory_unknown"
