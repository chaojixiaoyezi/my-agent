"""Cold and idle scheduler discovery costs on synthetic, fully isolated owner homes."""
from __future__ import annotations

import json
from contextlib import contextmanager

import pytest

from agent_py_agent.agent import owner_wake_discovery as wake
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
    root = home / "conversations" / "workspace"
    for name in ("urgent", "normal", "attempts"):
        (root / "wake_queue" / name).mkdir(parents=True)
    (root / "progress_policies").mkdir()
    return root


def _native():
    if not (wake.bounded_walk._native_directory_supported() and wake.nofollow_fs._supports_dir_fd()):
        pytest.skip("native directory handles unavailable")


def test_schedule_shares_only_the_verified_directory_prefix(owner, monkeypatch):
    _native()
    home, owner_id = owner
    root = _directories(home)
    assert wake.owner_wake_schedule(home, owner_id, root) == (True, False, None)
    reads = []
    original = wake.open_directory_beneath

    def counted(base, parts, **kwargs):
        reads.append((parts, kwargs.get("expected_identities")))
        return original(base, parts, **kwargs)

    monkeypatch.setattr(wake, "open_directory_beneath", counted)
    assert wake.owner_wake_schedule(home, owner_id, root, advance=False) == (True, False, None)
    empty = reads.copy()
    policy = root / "progress_policies" / "synthetic.json"
    policy.write_text(json.dumps({"policy_id": "p", "thread_id": "th", "next_due_at": 1234}), encoding="utf-8")
    assert wake.owner_wake_schedule(home, owner_id, root) == (True, False, 1234)
    assert len(empty) == 2
    assert all(parts == root.relative_to(home).parts for parts, _ in empty)
    assert empty[0][1] is None and empty[1][1]


@pytest.mark.parametrize("leaf", ["normal", "urgent", "attempts", "progress_policies"])
def test_refused_schedule_leaf_is_not_empty(owner, monkeypatch, leaf):
    _native()
    home, owner_id = owner
    root = _directories(home)
    assert wake.owner_wake_schedule(home, owner_id, root) == (True, False, None)
    original = wake.nofollow_fs._openat_directory

    def checked(parent, name, **kwargs):
        if name == leaf:
            raise PermissionError("synthetic unavailable directory")
        return original(parent, name, **kwargs)

    monkeypatch.setattr(wake.nofollow_fs, "_openat_directory", checked)
    assert wake.owner_wake_schedule(home, owner_id, root) == (False, False, None)


def test_failed_revalidation_invalidates_schedule(owner, monkeypatch):
    _native()
    home, owner_id = owner
    root = _directories(home)
    assert wake.owner_wake_schedule(home, owner_id, root) == (True, False, None)
    original = wake.open_directory_beneath

    def checked(base, parts, **kwargs):
        if kwargs.get("expected_identities"):
            raise FileNotFoundError("synthetic changed directory")
        return original(base, parts, **kwargs)

    monkeypatch.setattr(wake, "open_directory_beneath", checked)
    assert wake.owner_wake_schedule(home, owner_id, root, advance=False) == (False, False, None)


@pytest.mark.parametrize("portable", [False, True])
def test_no_queue_still_observes_policy(owner, monkeypatch, portable):
    if portable:
        monkeypatch.setattr(wake.bounded_walk, "_native_directory_supported", lambda: False)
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
    _native()
    home, owner_id = owner
    root = home / "conversations"
    root.mkdir()
    assert wake.owner_wake_schedule(home, owner_id, root) == (True, False, None)
    original = wake.open_directory_beneath
    published = []

    def changed(base, parts, **kwargs):
        if kwargs.get("expected_identities") and not published:
            folder = root / "progress_policies"
            folder.mkdir()
            (folder / "p.json").write_text(json.dumps({"policy_id": "p", "thread_id": "th", "next_due_at": 999}),
                                            encoding="utf-8")
            published.append(True)
        return original(base, parts, **kwargs)

    monkeypatch.setattr(wake, "open_directory_beneath", changed)
    assert wake.owner_wake_schedule(home, owner_id, root, advance=False) == (False, False, None)
    assert published
    assert wake.owner_wake_schedule(home, owner_id, root) == (True, False, 999)
