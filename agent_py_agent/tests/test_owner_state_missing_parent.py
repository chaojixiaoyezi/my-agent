"""没有决策统计来源时空闲；同一户有了第一份数据仍可正常导入。"""
from __future__ import annotations

import json

import pytest

from agent_py_agent.agent.io.sqlite_scope import ensure_private_sqlite_birth
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.storage_generation import raise_storage_generation
from agent_py_agent.agent.user_space import owner_state as state
from agent_py_agent.agent.user_space.core_state import DECISION, Snapshot


@pytest.fixture(params=("local/main", "providers/feishu/users/toy"))
def root(tmp_path, request):
    owner = tmp_path.resolve() / "owners" / request.param
    owner.mkdir(mode=0o700, parents=True)
    (owner / "data").mkdir(mode=0o700)
    runtime = owner / "runtime.db"
    ensure_private_sqlite_birth(runtime)
    RuntimeRepository(runtime)
    assert raise_storage_generation(runtime)
    return owner


def test_missing_directory_does_not_create_state(root):
    assert state.activate(root, DECISION, ready=True) == state.Result("idle")
    assert not (root / "data/decision").exists()
    assert not (root / "owner_state.sqlite3").exists()


def test_late_decision_counts_are_imported(root):
    assert state.activate(root, DECISION, ready=True) == state.Result("idle")
    source = root / "data/decision/reach_counts.json"
    source.parent.mkdir(mode=0o700)
    body = {"schema": "decision_reach.v1", "hours": {"3600": {"planning": {"called": 2}}}}
    source.write_text(json.dumps(body), encoding="utf-8")
    assert state.activate(root, DECISION, ready=True).state == "imported"
    assert Snapshot(*state.read_snapshot(root, DECISION)).payload(DECISION) == body


def test_missing_leaf_does_not_create_state(root):
    directory = root / "data/decision"
    directory.mkdir(mode=0o700)
    assert state.activate(root, DECISION, ready=True) == state.Result("idle")
    assert not list(directory.iterdir())
    assert not (root / "owner_state.sqlite3").exists()


def test_directory_disappearing_before_snapshot_is_busy(root, monkeypatch):
    directory = root / "data/decision"
    directory.mkdir(mode=0o700)
    read = state.read_bytes_snapshot_beneath

    def read_after_removal(base, parts, **kwargs):
        assert base == root and parts == ("data", "decision", "reach_counts.json")
        directory.rmdir()
        return read(base, parts, **kwargs)

    monkeypatch.setattr(state, "read_bytes_snapshot_beneath", read_after_removal)
    assert state.activate(root, DECISION, ready=True).state == "busy"
    assert not directory.exists()
    assert not (root / "owner_state.sqlite3").exists()
