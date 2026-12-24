import sqlite3
from threading import Event, Thread
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.subagents.coordination import creation_generation
from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.agent.subagents.models import SubAgentTask
from agent_py_agent.agent.subagents.services.persistence.run_index import (
    SubagentRunIndex,
    SubagentRunIndexUnavailable,
)
from agent_py_agent.agent.subagents.services.persistence.service import SubAgentPersistenceService


def task(run_id, status="RUNNING", *, root="scope"):
    return SubAgentTask(id=run_id, goal="evidence", thought="", plan=[], status=status, root_id=root, parent_id=root)


def inventory(directory):
    return {p.name: (p.lstat().st_ino, p.lstat().st_size, p.lstat().st_mtime_ns) for p in directory.iterdir()}


def test_cold_missing_corrupt_and_legacy_reads_do_not_migrate_or_create(tmp_path):
    def assert_unavailable(directory):
        before = inventory(directory) if directory.exists() else None
        reader = SubagentRunIndex(directory, read_only=True)
        with pytest.raises(SubagentRunIndexUnavailable):
            reader.known_ids(["anything"])
        assert (inventory(directory) if directory.exists() else None) == before

    missing = tmp_path / "missing"
    assert SubagentRunIndex(missing, read_only=True).known_ids(["anything"]) == set()
    assert not missing.exists()
    unindexed = tmp_path / "unindexed"
    (unindexed / "run-1").mkdir(parents=True, mode=0o700)
    unindexed.chmod(0o700)
    assert_unavailable(unindexed)
    for kind in ("corrupt", "legacy"):
        directory = tmp_path / kind
        directory.mkdir(mode=0o700)
        path = directory / ".run-index.sqlite3"
        if kind == "corrupt":
            path.write_bytes(b"not a sqlite file")
        else:
            conn = sqlite3.connect(path)
            try:
                conn.executescript("CREATE TABLE meta(key PRIMARY KEY,value); INSERT INTO meta VALUES('schema',3)")
            finally:
                conn.close()
        path.chmod(0o600)
        assert_unavailable(directory)


def test_committed_capacity_includes_known_terminal_and_pending_only_in_current_project(tmp_path):
    a_path, b_path = (tmp_path / name for name in ("owner-a", "owner-b"))
    for directory in (a_path, b_path):
        directory.mkdir(mode=0o700)
    a, b = SubagentRunIndex(a_path), SubagentRunIndex(b_path)
    a.upsert(task("a-open"))
    a.upsert(task("a-closed", "DONE"))
    a.mark_pending("a-pending")
    b.upsert(task("b-private"))
    before_a, before_b = inventory(a_path), inventory(b_path)

    reader = SubagentRunIndex(a_path, read_only=True)
    assert reader.active_counts()[0] == 2
    assert reader.known_ids(["a-open", "a-closed", "a-pending", "b-private"]) == {"a-open", "a-closed", "a-pending"}
    assert {
        key: value for key, value in inventory(a_path).items() if not key.endswith("-shm")
    } == {key: value for key, value in before_a.items() if not key.endswith("-shm")}
    assert inventory(a_path).keys() == before_a.keys()
    assert inventory(b_path) == before_b

    with a.connect(write=True) as db:
        db.execute("UPDATE meta SET value=0 WHERE key='complete'")
    with pytest.raises(SubagentRunIndexUnavailable, match="partial"):
        reader.known_ids(["a-open"])


def test_known_ids_uses_one_sql_transaction_during_concurrent_commit(tmp_path, monkeypatch):
    writer = SubagentRunIndex(tmp_path)
    writer.upsert(task("initial"))
    reader = SubagentRunIndex(tmp_path, read_only=True)
    reached, committed = Event(), Event()
    answers = []
    original = SubagentRunIndex._known_ids

    def barrier(db, candidate_ids):
        reached.set()
        if not committed.wait(8):
            raise AssertionError("writer could not commit while read snapshot was pinned")
        assert db.execute("SELECT count(*) FROM runs WHERE active=1").fetchone() == (1,)
        return original(db, candidate_ids)

    # 只在首个读事务中固定旧快照；下方复查必须开启提交后的新读事务。
    with monkeypatch.context() as pinned:
        pinned.setattr(SubagentRunIndex, "_known_ids", staticmethod(barrier))
        thread = Thread(target=lambda: answers.append(reader.known_ids(["initial", "new"])))
        thread.start()
        try:
            assert reached.wait(8)
            writer.upsert(task("new"))
        finally:
            committed.set()
            thread.join(8)
    assert not thread.is_alive()
    assert answers == [{"initial"}]
    assert reader.active_counts()[0] == 2
    assert reader.known_ids(["initial", "new"]) == {"initial", "new"}


def test_creation_generation_tracks_effective_commits_not_checkout_or_rollback(tmp_path):
    manager = SubAgentManager(tmp_path / "runs", workspace_root=tmp_path)
    index = manager.persistence.run_index
    # 初始化 guard 文件，单独比较逻辑写入，不把锁的首次建立当作代次通知。
    with manager.creation_guard():
        pass
    initial = creation_generation(manager.workspace)
    with manager.creation_guard(), index.connect(write=True):
        pass
    assert creation_generation(manager.workspace) == initial

    with pytest.raises(RuntimeError, match="fixture rollback"), manager.creation_guard(), index.connect(write=True) as db:
        index.upsert(task("discarded"), connection=db)
        raise RuntimeError("fixture rollback")
    assert creation_generation(manager.workspace) == initial
    assert index.known_ids(["discarded"]) == set()

    row = task("committed")
    with manager.creation_guard():
        index.upsert(row)
    published = creation_generation(manager.workspace)
    assert published != initial
    with manager.creation_guard():
        index.upsert(row)
    assert creation_generation(manager.workspace) == published
    with manager.creation_guard():
        row.status = "DONE"
        index.upsert(row)
    assert creation_generation(manager.workspace) != published


def test_two_writable_wrappers_deduplicate_background_recovery_for_same_project(tmp_path, monkeypatch):
    manager = SubAgentManager(tmp_path / "runs", workspace_root=tmp_path)
    first = manager.persistence
    second = SubAgentPersistenceService(manager)
    first.run_index.mark_pending("abandoned")
    started, release = Event(), Event()
    observed = []

    def maintenance():
        observed.append("first")
        started.set()
        assert release.wait(8)

    monkeypatch.setattr(first, "_maintain_run_index", maintenance)
    monkeypatch.setattr(second, "_maintain_run_index", lambda: observed.append("second"))
    first.prepare_run_index_for_read()
    try:
        assert started.wait(8)
        second.prepare_run_index_for_read()
        assert first._run_index_maintenance_thread is second._run_index_maintenance_thread
        assert observed == ["first"]
    finally:
        release.set()
        first._run_index_maintenance_thread.join(8)
    assert not first._run_index_maintenance_thread.is_alive()


def test_cold_service_without_owner_writer_does_not_start_maintenance(tmp_path):
    owned = tmp_path / "owned"
    (owned / "run-1").mkdir(parents=True, mode=0o700)
    owned.chmod(0o700)
    before = inventory(owned)
    service = SubAgentPersistenceService(SimpleNamespace(workspace=owned))
    report = service.list_runs_for_root_report("scope")
    assert report.coverage == "unknown"
    assert report.load_errors[0]["error_code"] == "SUBAGENT_RUN_INDEX_UNAVAILABLE"
    assert report.load_errors[0]["effect_outcome"] == "not_started"
    assert service._run_index_maintenance_thread is None
    assert inventory(owned) == before


def test_incomplete_wal_is_unavailable_without_recreating_missing_shm(tmp_path):
    writer = SubagentRunIndex(tmp_path)
    writer.upsert(task("present"))
    shm = tmp_path / ".run-index.sqlite3-shm"
    parked = tmp_path / "parked-shm"
    shm.replace(parked)
    try:
        before = inventory(tmp_path)
        reader = SubagentRunIndex(tmp_path, read_only=True)
        with pytest.raises(SubagentRunIndexUnavailable):
            reader.known_ids(["present"])
        assert inventory(tmp_path) == before
    finally:
        parked.replace(shm)
    assert reader.active_counts()[0] == 1
    assert reader.known_ids(["present"]) == {"present"}


@pytest.mark.parametrize("persist_sidecars", [True, False])
def test_last_writer_close_keeps_committed_snapshot_available(tmp_path, monkeypatch, persist_sidecars):
    from agent_py_agent.agent.io.sqlite_pool import invalidate

    if not persist_sidecars:
        monkeypatch.delattr(sqlite3, "SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE", raising=False)
    writer = SubagentRunIndex(tmp_path)
    writer.upsert(task("present"))
    invalidate(writer.path)
    before = inventory(tmp_path)
    reader = SubagentRunIndex(tmp_path, read_only=True)
    assert reader.active_counts()[0] == 1
    assert reader.known_ids(["present"]) == {"present"}
    assert inventory(tmp_path).keys() == before.keys()
    assert inventory(tmp_path)[writer.path.name] == before[writer.path.name]
