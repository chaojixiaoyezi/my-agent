from __future__ import annotations

import errno
import json
from collections import Counter
from pathlib import Path

import pytest

from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.conversation import store_wake_publication as publication
from agent_py_agent.agent.conversation.store_layout import ConversationStorage
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_errors import DataCorruptionError


def _signals(tmp_path):
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.get_or_create({"canonical_user_id": "wake-closeout", "now": 10.0})
    signals = tuple(store.wakes.raise_signal({
        "thread_id": thread.thread_id, "reason": "session_task", "urgency": urgency,
        "metadata": {"session_task_id": task_id}, "now": 20.0,
    }) for task_id, urgency in (("broken", "urgent"), ("healthy-a", "normal"), ("healthy-b", "normal")))
    store.storage.wake_task_index_path.unlink()
    return store, thread.thread_id, signals


def test_cold_rebuild_retains_healthy_positives_on_one_read_failure(tmp_path, monkeypatch):
    store, thread_id, (unreadable, healthy_a, healthy_b) = _signals(tmp_path)
    failed_path = store.storage.wake_signal_path(unreadable)
    saved = failed_path.read_bytes()
    original = Path.read_text
    problem = OSError(errno.EIO, "synthetic wake read")

    def fail_this_source(path, *args, **kwargs):
        if path == failed_path:
            raise problem
        return original(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", fail_this_source)
        with pytest.raises(DataCorruptionError) as failed:
            store.wakes.recover_task_responsibility_index()
        for task_id, healthy in (("healthy-a", healthy_a), ("healthy-b", healthy_b)):
            refs, incomplete = store.wakes.task_responsibility_report(thread_id, task_id)
            assert refs == [{"wake_signal_id": healthy.wake_signal_id, "phase": "published"}]
            assert incomplete is not None and unreadable.wake_signal_id in incomplete["message"]
        refs, incomplete = store.wakes.task_responsibility_report(thread_id, "broken")
        assert refs == [] and incomplete is not None
        assert str(failed_path) in str(failed.value) and str(problem) in str(failed.value)
        assert failed.value.__cause__ is problem
    assert failed_path.read_bytes() == saved

    store.wakes.recover_task_responsibility_index()
    assert store.wakes.task_responsibility_report(thread_id, "broken") == (
        [{"wake_signal_id": unreadable.wake_signal_id, "phase": "published"}], None,
    )


def test_repaired_original_reenables_explicit_recovery_without_replacing_index(tmp_path, monkeypatch):
    store, thread_id, (unreadable, _, _) = _signals(tmp_path)
    failed_path = store.storage.wake_signal_path(unreadable)
    original_generation = failed_path.stat().st_ino
    original = Path.read_text

    def unavailable_generation(path, *args, **kwargs):
        if path == failed_path and path.stat().st_ino == original_generation:
            raise json.JSONDecodeError("synthetic unreadable generation", "", 0)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", unavailable_generation)
    with pytest.raises(DataCorruptionError):
        store.wakes.recover_task_responsibility_index()
    before = store.storage.wake_task_index_path.stat().st_ino
    with pytest.raises(DataCorruptionError):
        store.wakes.recover_task_responsibility_index()
    assert store.storage.wake_task_index_path.stat().st_ino == before
    publication.write_private_json_file_atomic(failed_path, json.loads(failed_path.read_bytes()))
    assert store.storage.wake_task_index_path.stat().st_ino == before

    store.wakes.recover_task_responsibility_index()
    assert store.wakes.task_responsibility_report(thread_id, "broken") == (
        [{"wake_signal_id": unreadable.wake_signal_id, "phase": "published"}], None,
    )


def test_maintenance_keeps_paging_to_healthy_sources_despite_one_read_failure(tmp_path, monkeypatch):
    store, thread_id, (unreadable, healthy_a, healthy_b) = _signals(tmp_path)
    failed_path = store.storage.wake_signal_path(unreadable)
    original = Path.read_text
    failures = []
    problem = OSError(errno.EIO, "synthetic maintenance read")

    def fail_this_source(path, *args, **kwargs):
        if path == failed_path:
            failures.append(path)
            raise problem
        return original(path, *args, **kwargs)

    errors = []
    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", fail_this_source)
        for _ in range(16):
            try:
                assert publication.advance_root_wake_index(store.storage, limit=2) is False
            except DataCorruptionError as exc:
                errors.append(str(exc))
            if all(store.wakes.task_responsibility_report(thread_id, task_id)[0]
                   for task_id in ("healthy-a", "healthy-b")):
                break
        for task_id, healthy in (("healthy-a", healthy_a), ("healthy-b", healthy_b)):
            refs, incomplete = store.wakes.task_responsibility_report(thread_id, task_id)
            assert refs == [{"wake_signal_id": healthy.wake_signal_id, "phase": "published"}]
            assert incomplete is not None and str(problem) in incomplete["message"]
        assert errors and str(failed_path) in errors[0] and str(problem) in errors[0]
        assert failures == [failed_path], f"同一坏页重复读取 {len(failures)} 次"
    assert publication._task_index_coverage(store.storage) == "unknown"
    for _ in range(16):
        if publication.advance_root_wake_index(store.storage, limit=2):
            break
    else:
        pytest.fail("恢复单笔 I/O 后，维护仍未在既有游标走完覆盖")
    assert store.wakes.task_responsibility_report(thread_id, "broken") == (
        [{"wake_signal_id": unreadable.wake_signal_id, "phase": "published"}], None,
    )


def _closeout_page(tmp_path, k, w):
    home = tmp_path / "owner"
    workspaces = home / "workspace" / "runtime" / "workspaces"
    stores = [ConversationStore(workspaces / f"site-{i:02d}" / "conversations") for i in range(w)]
    repo = RuntimeRepository(home / "runtime.db")
    task_runs = []
    for i, store in enumerate(stores[:k]):
        task_id = f"task-closeout-{i}"
        thread = store.threads.get_or_create({"canonical_user_id": "task-closeout", "now": 10.0})
        store.tasks.bind({"task_id": task_id, "thread_id": thread.thread_id, "now": 20.0})
        store.tasks.update_status({"task_id": task_id, "status": "completed", "now": 30.0})
        created = repo.record_run_creation(
            owner_id="local/main", goal="closeout", conversation_task_id=task_id, run_id=task_id, role="main",
        )
        repo.settle_agent_run(agent_run_id=created["agent_run_id"], status="done", attempt_id=created["attempt_id"])
        task_runs.append(created["task_run_id"])

    return home, repo, stores, task_runs


def test_closeout_reuses_workspace_setup_and_retains_per_task_commit_proof(tmp_path, monkeypatch):
    k, w = 6, 12
    home, repo, _, task_runs = _closeout_page(tmp_path, k, w)
    workspace_setups = Counter()
    generation_reads = Counter()
    namespace_reads = Counter()
    storage_init = ConversationStorage.__init__
    generation = discovery._task_run_link_generation
    check_directory = discovery._task_run_link_directory_matches

    def count_setup(self, root, **kwargs):
        workspace_setups[Path(root).name] += 1
        return storage_init(self, root, **kwargs)

    def count_generation(path):
        generation_reads[path.name] += 1
        return generation(path)

    def count_directory(path, expected):
        namespace_reads[path] += 1
        return check_directory(path, expected)

    monkeypatch.setattr(ConversationStorage, "__init__", count_setup)
    monkeypatch.setattr(discovery, "_task_run_link_generation", count_generation)
    monkeypatch.setattr(discovery, "_task_run_link_directory_matches", count_directory)

    scan = discovery.unfinished_task_ids_slice(home, entry_limit=4096, time_budget=5.0)
    assert scan.complete and scan.cursor is None and scan.task_ids == ()
    assert all(repo.get_task_run(run_id)["closed_at"] > 0 for run_id in task_runs)
    assert (workspace_setups.total(), generation_reads.total(), namespace_reads.total()) == (
        w, k * (2 * w + 1), (k + 2) * (w + 1),
    )


def test_closeout_yields_during_workspace_lookup_without_reusing_stale_absence(tmp_path, monkeypatch):
    home, repo, stores, [task_run_id] = _closeout_page(tmp_path, 1, 12)
    clock = [0.0]
    generation = discovery._task_run_link_generation

    def charge_lookup(path):
        clock[0] += 1
        return generation(path)

    with monkeypatch.context() as patch:
        patch.setattr(discovery.time, "monotonic", lambda: clock[0])
        patch.setattr(discovery, "_task_run_link_generation", charge_lookup)
        scan = discovery.unfinished_task_ids_slice(home, entry_limit=4096, time_budget=0.5)
        assert scan.cursor is not None and clock[0] == 1.0, f"一拍关联点查 {clock[0]:g} 次"
    assert repo.get_task_run(task_run_id)["closed_at"] == 0

    # 同一户在含有目录的另一个正常工作区登记相同关联；续扫不能沿用前一拍的缺失证明。
    # 以同工作区业务入口建立当前关联，不直接改盘。
    duplicate_store = stores[-1]
    active_thread = duplicate_store.threads.get_or_create(
        {"canonical_user_id": "task-closeout-second", "now": 40.0}
    )
    active = duplicate_store.tasks.bind({
        "task_id": "task-closeout-0", "thread_id": active_thread.thread_id, "now": 50.0,
    })
    assert active.status == "active"
    finished = discovery.unfinished_task_ids_slice(
        home, cursor=scan.cursor, entry_limit=4096, time_budget=5.0,
    )
    assert finished.cursor is None
    assert repo.get_task_run(task_run_id)["closed_at"] == 0
