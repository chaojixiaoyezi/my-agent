"""同一步里记住“还没有”和小文件的内容：自己刚建、刚写的马上看得到，别人建的下一步看得到，有链接的照样拒绝。"""
from __future__ import annotations

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from agent_py_agent.agent.common import settled_files, step_looks
from agent_py_agent.agent.common.json_io import write_private_json_file_atomic_unlocked
from agent_py_agent.agent.common.nofollow_fs import NoFollowPathError
from agent_py_agent.agent.conversation.message_replay import _REPLAY_BUFFER_MAX_BYTES, _ReplayWindow
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.memory_store.jsonl import JsonlMemory
from agent_py_agent.agent.runtime_db.recovery_guard import sqlite_wakeup
from agent_py_agent.agent.subagents.services.persistence.service import load_subagent_task
from agent_py_agent.agent.user_space import kept_files

KEPT_VIEW = False


@pytest.fixture
def later(monkeypatch):
    """刚写的文件看起来已经放了一会儿：只拨“看的时刻”，不动文件自己的时间。"""
    monkeypatch.setattr(settled_files, "cache_entry_trustworthy", lambda ns: time.time_ns() + 5_000_000_000 - ns >= 2_000_000_000)


def _bytes(name):
    with open(name, "rb") as handle:
        return handle.read()


def _elsewhere(work):
    with ThreadPoolExecutor(max_workers=1) as other:
        return other.submit(work).result()


def test_a_folder_made_by_someone_else_counts_from_the_next_step(tmp_path):
    root = tmp_path.resolve()
    target = root / "later" / "deep" / "name"
    with sqlite_wakeup(True):
        assert step_looks.step_real_path(root) == root
        assert step_looks.step_real_path(target) == target
        _elsewhere(lambda: (root / "later").symlink_to(root / "elsewhere"))
    with sqlite_wakeup(True):
        assert step_looks.step_real_path(target) == root / "elsewhere" / "deep" / "name"


def test_a_link_above_a_missing_name_is_always_followed(tmp_path):
    root = tmp_path.resolve()
    (root / "real").mkdir()
    (root / "link").symlink_to(root / "real")
    with sqlite_wakeup(True):
        assert step_looks.step_real_path(root) == root
        assert step_looks.step_real_path(root / "link" / "missing" / "name") == root / "real" / "missing" / "name"


def test_the_first_archive_made_by_another_thread_is_seen_in_the_same_step(tmp_path):
    root = tmp_path / "gateway"
    root.mkdir()

    def archive():
        (root / "archive").mkdir()
        kept_files.note_archive(root)

    with sqlite_wakeup(True):
        assert kept_files.has_archive(root) is False
        _elsewhere(archive)
        assert kept_files.has_archive(root) is True


def test_a_small_private_file_written_later_in_the_step_is_read_new(tmp_path, later):
    path = tmp_path / "policy.json"
    with sqlite_wakeup(True):
        assert step_looks.private_file(tmp_path, ("policy.json",)) is None
        write_private_json_file_atomic_unlocked(path, {"n": 1})
        assert json.loads(step_looks.private_file(tmp_path, ("policy.json",))) == {"n": 1}
        write_private_json_file_atomic_unlocked(path, {"n": 2})
        assert json.loads(step_looks.private_file(tmp_path, ("policy.json",))) == {"n": 2}
        assert json.loads(step_looks.file_bytes(path, _bytes)) == {"n": 2}


def test_a_folder_that_is_a_link_is_refused_even_after_an_unchecked_reader(tmp_path, later):
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / "policy.json").write_text("{}", encoding="utf-8")
    (tmp_path / "link").symlink_to(tmp_path / "real")
    with sqlite_wakeup(True):
        for _ in range(2):
            assert step_looks.file_bytes(tmp_path / "link" / "policy.json", _bytes) == b"{}"
            with pytest.raises(NoFollowPathError):
                step_looks.private_file(tmp_path, ("link", "policy.json"))


def test_a_task_link_is_found_as_soon_as_it_is_written_or_its_lock_is_held(tmp_path):
    store, other = ConversationStore(tmp_path / "conversations"), ConversationStore(tmp_path / "conversations")
    thread = store.threads.get_or_create({"canonical_user_id": "u", "channel": "cli", "channel_conversation_id": "c",
                                          "channel_user_id": "u"})

    def link(writer, name):
        writer.tasks.bind({"task_id": name, "thread_id": thread.thread_id, "goal": name, "status": "active"})

    with sqlite_wakeup(True):
        assert store.tasks.load("mine") is None and store.tasks.load("theirs") is None
        link(store, "mine")
        assert store.tasks.load("mine").goal == "mine"
        _elsewhere(lambda: link(other, "theirs"))
        with store.tasks.transition_guard("theirs"):
            assert store.tasks.load("theirs").goal == "theirs"


def test_a_subagent_record_created_after_a_look_is_found(tmp_path):
    folder = tmp_path / "run-orchard"
    with sqlite_wakeup(True):
        with pytest.raises(FileNotFoundError):
            load_subagent_task(tmp_path, "run-orchard")
        folder.mkdir()
        (folder / "task.json").write_text(json.dumps({"id": "run-orchard", "goal": "count trees", "thought": "", "plan": []}), encoding="utf-8")
        assert load_subagent_task(tmp_path, "run-orchard").goal == "count trees"


def test_a_memory_saved_after_a_search_is_found_in_the_same_step(tmp_path):
    memory = JsonlMemory(tmp_path / "memory.jsonl")
    memory.add("user", "the harbour opens at seven")
    with sqlite_wakeup(True):
        assert not [row for row in memory.search("orchard", top_k=5) if "orchard" in row.content]
        memory.add("user", "the orchard closes at nine")
        assert [row.content for row in memory.search("orchard", top_k=5) if "orchard" in row.content] == ["the orchard closes at nine"]


def test_reading_back_a_long_range_in_blocks_returns_every_byte(tmp_path):
    body = os.urandom(_REPLAY_BUFFER_MAX_BYTES * 2 + 777)
    path = tmp_path / "thread.jsonl"
    path.write_bytes(body)
    descriptor = os.open(path, os.O_RDONLY)
    try:
        window, step = _ReplayWindow(descriptor, 100, len(body)), 60_001
        for offset in (*range(100, len(body), step), 100, _REPLAY_BUFFER_MAX_BYTES + 90):
            window.seek(offset)
            assert window.read(step) == body[offset:offset + step]
        window.seek(100)
        assert window.read(_REPLAY_BUFFER_MAX_BYTES + 5000) == body[100:_REPLAY_BUFFER_MAX_BYTES + 5100]
        window.seek(len(body) - 10)
        assert window.read(50) == body[-10:]  # 文件变短：读到多少给多少，由调用方按长度拒绝
    finally:
        os.close(descriptor)
