"""两个进程同时预留同一个派活键，先落库的任务不能失联。"""
import multiprocessing
from concurrent.futures import ProcessPoolExecutor

import pytest

from agent_py_agent.agent.conversation import ConversationStore, session_tasks
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.home_layout import home_paths


def _create(owner, draft):
    with kept_files.writable_process_scope():
        try:
            return ConversationStore(owner / "conversations").session_tasks.create(draft).task_id
        finally:
            kept_files.close_connections(owner, scope="user")


def test_first_reservation_survives_competing_process(tmp_path, monkeypatch):
    owner = home_paths(tmp_path).owner_home_dir
    store = ConversationStore(owner / "conversations")
    thread = store.threads.create(owner_id="local/main")
    tasks = store.session_tasks
    draft = session_tasks.SessionTaskDraft(
        thread.thread_id, thread.thread_id, "派活", dedupe_key="one", body_dedupe_key="body",
    )
    new_id = session_tasks.new_id
    winners = []
    with ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn")) as pool:
        def interleave(prefix):
            if prefix == "stask":
                winners.append(pool.submit(_create, owner, draft).result(timeout=20))
            return new_id(prefix)

        monkeypatch.setattr(session_tasks, "new_id", interleave)
        with pytest.raises(BlockingIOError):
            tasks.create(draft)
    assert len(winners) == 1
    assert tasks.find_by_dedupe_key("one").task_id == winners[0]
    assert tasks.load_by_body_dedupe_key("body").task_id == winners[0]
    assert tasks.create(draft).task_id == winners[0]
    assert [task.task_id for task in tasks.list_report()[0]] == winners
