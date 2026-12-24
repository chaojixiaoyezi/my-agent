"""Cold and idle scheduler discovery costs on synthetic, fully isolated owner homes."""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager

import pytest

from agent_py_agent.agent import owner_wake_discovery as wake
from agent_py_agent.agent.common import bounded_walk, step_looks
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository


@pytest.fixture(params=("local/main", "providers/feishu/users/synthetic"))
def owner(tmp_path, request):
    home = tmp_path / "owners" / request.param
    home.mkdir(parents=True)
    return home, request.param


@pytest.mark.parametrize("cursor", [None, "{}"])
def test_quiet_runtime_reconciles_in_one_read_lease(owner, monkeypatch, cursor):
    home, owner_id = owner
    writer = RuntimeRepository(home / "runtime.db")
    reader = RuntimeRepository(writer.db_path, existing_only=True)
    if cursor is not None:
        with writer.transaction() as conn:
            conn.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES(?,?)", ("task_run_closeout.cursor", cursor))

    leases = []
    original = RuntimeRepository._runtime_connection

    @contextmanager
    def counted(self, **kwargs):
        with original(self, **kwargs) as conn:
            leases.append((self.existing_only, self.read_only))
            yield conn

    monkeypatch.setattr(RuntimeRepository, "_runtime_connection", counted)
    for _ in range(3):
        assert not reader.next_open_task_runs_reconcile_page()
    idle = leases.copy()
    run = writer.record_run_creation(owner_id=owner_id, goal="synthetic", conversation_task_id="task",
                                     run_id="run", role="main")
    rows = reader.next_open_task_runs_reconcile_page()
    assert [item["task_run_id"] for item in rows] == [run["task_run_id"]]
    assert idle == [(True, True)] * 3


@pytest.mark.parametrize("cursor", ['{"after_created_at":123,"after_task_run_id":"prior"}', "bad"])
def test_reconcile_still_repairs_noncanonical_cursor(owner, cursor):
    home, _ = owner
    writer = RuntimeRepository(home / "runtime.db")
    reader = RuntimeRepository(writer.db_path, existing_only=True)
    key = "task_run_closeout.cursor"
    with writer.transaction() as conn:
        conn.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES(?,?)", (key, cursor))
    assert reader.next_open_task_runs_reconcile_page() == []
    with writer._runtime_connection() as conn:
        assert conn.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()["value"] == "{}"


def _directories(home):
    root = home / "conversations"
    for name in ("urgent", "normal", "attempts"):
        (root / "wake_queue" / name).mkdir(parents=True)
    (root / "progress_policies").mkdir()
    return root


def _looks(monkeypatch, home):
    """数一次判断在这个人的目录里看了几处、打开了几处；数据库自己的文件不算。"""
    seen = []
    for name in ("lstat", "stat", "open"):
        original = getattr(os, name)

        def counted(target, *args, _original=original, _name=name, **kwargs):
            if isinstance(target, (str, os.PathLike)) and str(target).startswith(str(home)) \
                    and "runtime.db" not in str(target):
                seen.append((_name, str(target)))
            return _original(target, *args, **kwargs)

        monkeypatch.setattr(os, name, counted)
    return seen


def test_unchanged_schedule_takes_one_look_per_folder(owner, monkeypatch):
    home, owner_id = owner
    root = _directories(home)
    assert wake.owner_wake_schedule(home, owner_id, root) == (True, False, None)
    with monkeypatch.context() as patch:
        seen = _looks(patch, home)
        with step_looks.one_step():
            assert wake.owner_wake_schedule(home, owner_id, root, advance=False) == (True, False, None)
        quiet = seen.copy()
    policy = root / "progress_policies" / "synthetic.json"
    policy.write_text(json.dumps({"policy_id": "p", "thread_id": "th", "next_due_at": 1234}), encoding="utf-8")
    assert wake.owner_wake_schedule(home, owner_id, root) == (True, False, 1234)
    looked = [target for _name, target in quiet]
    sources = {str(root / leaf) for leaf in ("wake_queue/urgent", "wake_queue/normal", "wake_queue/attempts", "progress_policies")}
    assert {target: looked.count(target) for target in sources} == dict.fromkeys(sources, 1), quiet
    # 除了四处来源，最多再看它们上面的三级文件夹
    assert set(looked) <= sources | {str(home), str(root), str(root / "wake_queue")}


@pytest.mark.parametrize("leaf", ["attempts", "progress_policies"])
def test_refused_schedule_leaf_is_not_empty(owner, leaf):
    home, owner_id = owner
    root = _directories(home)
    assert wake.owner_wake_schedule(home, owner_id, root) == (True, False, None)
    folder = root / "progress_policies" if leaf == "progress_policies" else root / "wake_queue" / leaf
    folder.rmdir()
    elsewhere = home / "elsewhere"
    elsewhere.mkdir()
    folder.symlink_to(elsewhere, target_is_directory=True)
    assert wake.owner_wake_schedule(home, owner_id, root) == (False, False, None)


@pytest.mark.parametrize("leaf", ["normal", "urgent"])
def test_unreadable_queue_rows_are_not_an_empty_queue(owner, monkeypatch, leaf):
    home, owner_id = owner
    root = _directories(home)
    assert wake.owner_wake_schedule(home, owner_id, root) == (True, False, None)
    original = wake.kept_files.probe_dir_generation

    def checked(directory, **kwargs):
        if directory.name == leaf:
            raise sqlite3.OperationalError("synthetic unavailable database")
        return original(directory, **kwargs)

    monkeypatch.setattr(wake.kept_files, "probe_dir_generation", checked)
    assert wake.owner_wake_schedule(home, owner_id, root) == (False, False, None)


def test_failed_revalidation_invalidates_schedule(owner, monkeypatch):
    home, owner_id = owner
    root = _directories(home)
    assert wake.owner_wake_schedule(home, owner_id, root) == (True, False, None)
    original = os.lstat

    def checked(target, *args, **kwargs):
        if str(target).endswith("progress_policies"):
            raise PermissionError("synthetic unavailable directory")
        return original(target, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "lstat", checked)
        assert wake.owner_wake_schedule(home, owner_id, root, advance=False) == (False, False, None)
    assert wake.owner_wake_schedule(home, owner_id, root, advance=False) == (False, False, None)
    assert wake.owner_wake_schedule(home, owner_id, root) == (True, False, None)


@pytest.mark.parametrize("portable", [False, True])
def test_no_queue_still_observes_policy(owner, monkeypatch, portable):
    if portable:
        monkeypatch.setattr(bounded_walk, "_native_directory_supported", lambda: False)
    home, owner_id = owner
    root = home / "conversations"
    root.mkdir()
    assert wake.owner_wake_schedule(home, owner_id, root) == (True, False, None)
    policy = root / "progress_policies"
    policy.mkdir()
    (policy / "p.json").write_text(json.dumps({"policy_id": "p", "thread_id": "th", "next_due_at": 555}),
                                   encoding="utf-8")
    assert wake.owner_wake_schedule(home, owner_id, root) == (True, False, 555)


def test_new_policy_directory_during_observation_invalidates_quiet_schedule(owner, monkeypatch):
    home, owner_id = owner
    root = home / "conversations"
    root.mkdir()
    original = wake.pending_schedule_stamp
    published = []

    def appears_after_the_first_look(store_root):
        stamp = original(store_root)
        if not published:
            folder = root / "progress_policies"
            folder.mkdir()
            (folder / "p.json").write_text(json.dumps({"policy_id": "p", "thread_id": "th", "next_due_at": 999}),
                                            encoding="utf-8")
            published.append(True)
        return stamp

    monkeypatch.setattr(wake, "pending_schedule_stamp", appears_after_the_first_look)
    assert wake.owner_wake_schedule(home, owner_id, root) == (False, False, None)
    assert published
    assert wake.owner_wake_schedule(home, owner_id, root) == (True, False, 999)
