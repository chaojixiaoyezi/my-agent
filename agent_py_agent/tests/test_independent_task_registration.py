"""独立任务先落详情，再让会话公布活动编号。"""
import os

import pytest

from agent_py_agent.agent.conversation.models import TASK_LINK_PACK_ORIGIN
from agent_py_agent.agent.conversation.task_promotion import _reserve_successor_creation
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.test_ask_flush import _observe_commits
from agent_py_agent.tests.test_ask_repairs import _OWNERS, _person


@pytest.mark.parametrize("owner", _OWNERS)
@pytest.mark.parametrize("reserve", [False, True])
def test_first_link_before_paged_registration(tmp_path, monkeypatch, owner, reserve):
    with kept_files.writable_process_scope(True):
        _, store, thread = _person(tmp_path, owner)
        task = {"task_id": "child", "thread_id": thread.thread_id, "goal": "核对"}
        path = store.storage.task_path("child")
        events = []
        sync = os.fsync

        def record(fd):
            sync(fd)
            events.append(("sync", os.fstat(fd).st_ino, []))

        monkeypatch.setattr(os, "fsync", record)
        store.tasks.bind({**task, "task_id": "message"}, pack_origin=TASK_LINK_PACK_ORIGIN)
        assert store.threads.require(thread.thread_id).task_history_version == 1
        assert ("sync", store.storage.task_path("message").stat().st_ino, []) not in events
        events.clear()
        _observe_commits(monkeypatch, events)
        if reserve:
            assert _reserve_successor_creation(store, task, selection=None)[1]
        store.tasks.bind(task)
        assert "child" in store.threads.require(thread.thread_id).active_task_ids
        commit = next(i for i, (kind, level, stack) in enumerate(events)
                      if kind == "runtime" and level == 2 and "update_thread_index" in stack)
        file_sync = events.index(("sync", path.stat().st_ino, []))
        assert file_sync < events.index(("sync", path.parent.stat().st_ino, []), file_sync) < commit
        events.clear()
        store.tasks.bind({**task, "run_epoch": 2})
        assert store.tasks.load("child").run_epoch == 2
        assert ("sync", path.stat().st_ino, []) not in events
