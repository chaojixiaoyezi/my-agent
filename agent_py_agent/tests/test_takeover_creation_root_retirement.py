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
