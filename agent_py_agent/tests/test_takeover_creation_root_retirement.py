"""创建根的文件回收复用项目锁和真实任务终态。"""
from contextlib import nullcontext
from multiprocessing import get_context
from threading import Event, Thread

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.subagents.coordination import (
    _root_guard_path,
    creation_generation,
    note_creation_commit,
    retire_subagent_creation_root,
    subagent_root_creation_guard,
)
from agent_py_agent.agent.subagents.models import SubAgentTask
from agent_py_agent.agent.subagents.services.persistence.run_index import SubagentRunIndex


def _commit_after_snapshot(workspace, ready, proceed, returned):
    before = creation_generation(workspace, root_id="original")
    ready.set()
    if proceed.wait(20):
        with subagent_root_creation_guard(workspace, "original"):
            returned.put((before, creation_generation(workspace, root_id="original")))


def test_late_process_with_missing_old_generation_cannot_span_publish_and_retirement(tmp_path):
    process = get_context("spawn")
    ready, proceed = process.Event(), process.Event()
    returned = process.Queue()
    old = process.Process(target=_commit_after_snapshot, args=(tmp_path, ready, proceed, returned))
    old.start()
    try:
        assert ready.wait(20)
        assert list(tmp_path.iterdir()) == []
        with subagent_root_creation_guard(tmp_path, "original"):
            note_creation_commit(tmp_path)
        assert retire_subagent_creation_root(tmp_path, "original", verified_inactive=lambda: nullcontext(True))
        marker = _root_guard_path(tmp_path, "original")
        assert not marker.exists()
        assert not marker.with_suffix(".lock").exists()
        proceed.set()
        before, after = returned.get(timeout=20)
        assert before[1] is after[1] is None
        assert before[2] != after[2]
    finally:
        proceed.set()
        old.join(20)
        if old.is_alive():
            old.terminate()
            old.join(5)
        returned.close()
    assert old.exitcode == 0


def test_waiter_keeps_original_inode_and_other_root_remains_independent(tmp_path):
    if json_io.fcntl is None:
        pytest.skip("此平台的项目共享锁使用安全排他降级")
    locking = Event()
    entered = Event()
    busy_retirement = []

    def try_retirement():
        busy_retirement.append(retire_subagent_creation_root(tmp_path, "same", verified_inactive=lambda: nullcontext(True)))

    def other_root():
        with subagent_root_creation_guard(tmp_path, "other"):
            note_creation_commit(tmp_path)

    def waiter():
        locking.set()
        with subagent_root_creation_guard(tmp_path, "same"):
            entered.set()

    with subagent_root_creation_guard(tmp_path, "same"):
        path = _root_guard_path(tmp_path, "same").with_suffix(".lock")
        original = path.stat().st_ino
        thread = Thread(target=waiter)
        thread.start()
        assert locking.wait(10)
        assert not entered.is_set()
        other = Thread(target=other_root)
        other.start()
        other.join(10)
        assert not other.is_alive()
        assert _root_guard_path(tmp_path, "other").is_file()
        retirement = Thread(target=try_retirement)
        retirement.start()
        retirement.join(10)
        assert busy_retirement == [False]
        assert path.stat().st_ino == original
    assert entered.wait(10)
    thread.join(10)
    assert retire_subagent_creation_root(tmp_path, "same", verified_inactive=lambda: nullcontext(True))


def test_canonical_task_terminal_hook_keeps_live_pending_and_unbound_roots(tmp_path):
    workspace = tmp_path / "subagents"
    workspace.mkdir(mode=0o700)
    writer = SubagentRunIndex(workspace)
    store = ConversationStore(tmp_path / "conversations", subagent_workspace=workspace)
    thread = store.threads.create()
    for root in ("inactive", "live", "unknown"):
        store.tasks.bind({"thread_id": thread.thread_id, "task_id": root, "goal": root})
        with subagent_root_creation_guard(workspace, root):
            note_creation_commit(workspace)
        if root == "inactive":
            writer.upsert(SubAgentTask(id="ended-child", root_id=root, goal="已结束", thought="", plan=[], status="DONE"))
        if root == "live":
            writer.upsert(SubAgentTask(id="running-child", root_id=root, goal="执行中", thought="", plan=[], status="RUNNING"))
        if root == "unknown":
            writer.mark_pending("legacy-unknown")
        assert store.tasks.update_status({"task_id": root, "status": "done"}).status == "done"
        assert _root_guard_path(workspace, root).exists() == (root != "inactive")
    readonly = ConversationStore(tmp_path / "conversations", initialize=False, subagent_workspace=workspace)
    assert readonly.tasks.load("live").status == "done"
    assert _root_guard_path(workspace, "live").exists()
    writer.upsert(SubAgentTask(id="running-child", root_id="live", goal="已结束", thought="", plan=[], status="DONE"))
    with writer.connect(write=True) as db:
        db.execute("DELETE FROM runs WHERE run_id=?", ("legacy-unknown",))
    assert store.tasks.update_status({"task_id": "live", "status": "done"}).status == "done"
    assert not _root_guard_path(workspace, "live").exists()


def test_deferred_hint_is_recovered_after_restart_for_only_the_registered_project(tmp_path):
    import time
    from types import SimpleNamespace

    from agent_py_agent.agent.conversation.agent_activity import maintain_registered_creation_roots
    from agent_py_agent.agent.subagents.manager import SubAgentManager
    from agent_py_agent.agent.subagents.services.persistence.owner_capacity import (
        release_owner_reservation,
        reserve_owner_batch,
    )

    home = SimpleNamespace(owner_home_dir=tmp_path, owner_workspace_dir=tmp_path / "workspace")
    first = tmp_path / "first"
    second = tmp_path / "unregistered"
    for project in (first, second):
        project.mkdir(mode=0o700)
        manager = SubAgentManager(project / "subagents", owner_home_dir=tmp_path, workspace_root=project)
        workspace = manager.workspace
        index = manager.persistence.run_index
        if project == first:
            reservation = reserve_owner_batch(manager, count=1, run_ids=["owned"], caps={"owner_cap": 50}).reservation
            release_owner_reservation(reservation)
        store = ConversationStore(project / "conversations", subagent_workspace=workspace)
        thread = store.threads.create()
        store.tasks.bind({"thread_id": thread.thread_id, "task_id": "root", "goal": "等待旧孩子"})
        with subagent_root_creation_guard(workspace, "root"):
            note_creation_commit(workspace)
        index.upsert(SubAgentTask(id="child", root_id="root", goal="运行", thought="", plan=[], status="RUNNING"))
        assert store.tasks.update_status({"task_id": "root", "status": "done"}).status == "done"
        assert len(index.due_creation_root_retirements(time.time(), limit=4)) == 1
        assert _root_guard_path(workspace, "root").is_file()
        index.upsert(SubAgentTask(id="child", root_id="root", goal="结束", thought="", plan=[], status="DONE"))
    first_store = ConversationStore(first / "conversations", initialize=False)
    successor = first_store.tasks.bind({"thread_id": first_store.tasks.load("root").thread_id,
                                       "task_id": "successor", "goal": "换代后的执行", "run_epoch": 2})
    with subagent_root_creation_guard(first / "subagents", "successor"):
        note_creation_commit(first / "subagents")
    first_index = SubagentRunIndex(first / "subagents")
    first_index.defer_creation_root_retirement("successor", successor.thread_id, 1, str(first_store.storage.root))
    # 新对象仅从 owner 注册与 SQLite 提示重建，无原 worker 或 Agent 内存。
    fresh_home = SimpleNamespace(owner_home_dir=home.owner_home_dir, owner_workspace_dir=home.owner_workspace_dir)
    report = maintain_registered_creation_roots(fresh_home, "", now=time.time(), deadline=time.monotonic() + 15, limit=24)
    assert report["examined"] == 2 and report["retired"] == 1, report
    assert not first_index.due_creation_root_retirements(time.time(), limit=4)
    assert _root_guard_path(first / "subagents", "successor").exists()
    assert not _root_guard_path(first / "subagents", "root").exists()
    assert _root_guard_path(second / "subagents", "root").exists()
