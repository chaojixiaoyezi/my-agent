"""同一步里记住的“没有”不能拿来下结论：别的线程刚写出来的记录，下一次问就要看得见。"""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.capability.skill_snapshot import SkillSnapshot, SkillSnapshotError
from agent_py_agent.agent.capability.task_references import scope_main_task_references
from agent_py_agent.agent.common import step_looks
from agent_py_agent.agent.conversation import ConversationStore, store_threads, task_history
from agent_py_agent.agent.runtime_db.recovery_guard import sqlite_wakeup
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.schema import runtime_db_path
from agent_py_agent.agent.subagents.services.persistence.service import SubAgentPersistenceService
from agent_py_agent.agent.user_space import task_record_pack, turn_file_pack

KEPT_VIEW = False


@pytest.fixture()
def owner_home(tmp_path):
    return tmp_path / "owners" / "providers" / "feishu" / "users" / "ou_step0001"


def _elsewhere(work):
    with ThreadPoolExecutor(1) as other:
        return other.submit(work).result()


def _thread(store, name="talk"):
    return store.threads.get_or_create({
        "canonical_user_id": "owner", "channel": "feishu", "channel_conversation_id": name, "channel_user_id": "actor"})


def test_a_task_another_thread_has_just_written_is_found_in_the_same_step(owner_home):
    store = ConversationStore(owner_home / "conversations")
    thread = _thread(store)
    agent = SimpleNamespace(conversation_store=store)
    attrs = {"conversation_task_id": "task-pear", "conversation_thread_id": thread.thread_id}
    empty = SkillSnapshot((), (), "fixture", "feishu/ou_step0001", "")
    with sqlite_wakeup(True):
        assert store.tasks.load_report("task-pear") == (None, None)
        assert store.tasks.thread_for_report("task-pear") == (None, None)
        with pytest.raises(SkillSnapshotError, match="SKILL_TASK_BINDING_INVALID"):
            scope_main_task_references(agent, empty, attrs)
        _elsewhere(lambda: store.tasks.bind({"thread_id": thread.thread_id, "task_id": "task-pear", "goal": "洗梨"}))
        assert scope_main_task_references(agent, empty, attrs) is not None
        assert store.tasks.load_report("task-pear")[0].goal == "洗梨"
        assert store.tasks.thread_for_report("task-pear")[0].thread_id == thread.thread_id


def test_a_record_that_stays_missing_is_searched_for_once_per_step(tmp_path):
    path, searched = tmp_path / "nothing.json", []

    def search():
        searched.append(1)
        return path.read_text(encoding="utf-8") if path.exists() else None

    def ask():
        return step_looks.unless_missing(path, search, lambda found: found is None)

    with sqlite_wakeup(True):
        assert ask() is None and ask() is None and len(searched) == 1
        path.write_text("here", encoding="utf-8")
        assert ask() == ask() == "here"


def test_the_first_sentence_written_by_another_thread_keeps_the_conversation(owner_home):
    store = ConversationStore(owner_home / "conversations")
    thread = _thread(store)
    with sqlite_wakeup(True):
        assert store_threads._usable_thread(store, thread)  # 新会话还没有正文
        _elsewhere(lambda: store.messages.append({"thread_id": thread.thread_id, "role": "user", "content": "买梨"}))
        used = SimpleNamespace(thread_id=thread.thread_id, compact_generation=0, compacted_through_byte_offset=0,
                               compacted_through_message_id="", model_context_usage={"current_tokens": 12})
        assert store_threads._usable_thread(store, used)
        Path(store.storage.message_path(thread.thread_id)).unlink()
        step_looks.forget_all()
        assert not store_threads._usable_thread(store, used)  # 真的丢了照旧换新会话


def test_a_history_index_built_by_another_thread_is_not_called_lost(tmp_path):
    root, thread = tmp_path / "task_history" / "talk", SimpleNamespace(task_history_version=1)
    with sqlite_wakeup(True):
        assert task_history.read_manifest(root, thread, once_per_step=True) is None

        def build():
            root.mkdir(parents=True)
            (root / "index.json").write_text(json.dumps({"version": 1, "count": 3}), encoding="utf-8")

        _elsewhere(build)
        assert task_history.read_manifest(root, thread, once_per_step=True)["count"] == 3


def test_a_history_index_finished_by_another_thread_is_not_called_unfinished(tmp_path):
    root, thread = tmp_path / "task_history" / "talk", SimpleNamespace(task_history_version=1)
    root.mkdir(parents=True)

    def write(incomplete):
        (root / "index.json").write_text(json.dumps({"version": 1, "count": 3, "incomplete": incomplete}), encoding="utf-8")

    write(True)
    with sqlite_wakeup(True):
        assert task_history.read_manifest(root, thread, once_per_step=True)["incomplete"] is True
        _elsewhere(lambda: write(False))
        assert task_history.read_manifest(root, thread, once_per_step=True)["incomplete"] is False


def test_the_first_pack_made_by_another_thread_is_found_in_the_same_step(owner_home):
    owner_home.mkdir(parents=True)
    streams = task_record_pack.TASK_RECORD_STREAM, task_record_pack.TASK_MEMBER_STREAM, turn_file_pack.BUNDLE_STREAM
    with sqlite_wakeup(True):
        assert step_looks.entry(owner_home) is not None and step_looks.entry(owner_home / "archive") is None
        assert not any(turn_file_pack.has_packed_stream(owner_home, stream) for stream in streams)
        _elsewhere(lambda: [(owner_home / "archive" / "segments" / stream).mkdir(parents=True) for stream in streams])
        assert all(turn_file_pack.has_packed_stream(owner_home, stream) for stream in streams)


def _helpers(owner_home):
    return SubAgentPersistenceService(SimpleNamespace(
        workspace=owner_home / "workspace" / "subagents", owner_home_dir=owner_home,
        runtime_db=RuntimeRepository(runtime_db_path(owner_home)), creation_guard=lambda **_: None))


def test_an_index_of_helpers_made_by_another_thread_has_an_identity(owner_home):
    owner_home.mkdir(parents=True, mode=0o700)
    helpers = _helpers(owner_home)
    with sqlite_wakeup(True):
        assert helpers._run_index_identity() is None

        def first_helper():
            other = _helpers(owner_home)
            other.open_subagent_stores()
            (other.run_index.workspace / "run-pear").mkdir()

        _elsewhere(first_helper)
        made = helpers.run_index.path.lstat()
        assert helpers._run_index_identity() == (made.st_dev, made.st_ino)
