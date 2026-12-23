"""主身份的 Agent 在构造时就打开的可重建索引：写坏了先保全再重建，不能让整个网关起不来，也不能丢历史和到期轮次。"""
import gc
import random
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from agent_py_agent.agent.collaboration.store import CollaborationStore
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.io.sqlite_pool import retire_idle_connections
from agent_py_agent.agent.local_storage.records import LocalRecordInput
from agent_py_agent.agent.local_storage.store import LocalStore
from agent_py_agent.agent.scheduler.repository import SchedulerRepository
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.tests.test_res_w14_scheduler_history_self_heal import (
    _create_job,
    _finish_due_run,
    _maintain_until_complete,
)


def _half(content):
    return content[: len(content) // 2]


def _schema_page(content):
    return content[:100] + random.Random(2).randbytes(3996) + content[4096:]


def _random(content):
    return random.Random(1).randbytes(len(content))


DAMAGE = pytest.mark.parametrize("damage", [_half, _schema_page, _random], ids=["cut_in_half", "schema_page", "random_bytes"])


def _repository(home, due=None):
    return SchedulerRepository(home / "owners" / "local" / "main" / "data" / "scheduler", owner_provider="local",
                               owner_kind="main", owner_id="local/main", due_owner_id="main", due_index=due)


def _break(path, damage):
    """上一代进程已退出，它的 WAL 已并回主文件；留下的主文件写坏了。"""
    gc.collect()
    retire_idle_connections(now=float("inf"), path=path)
    for tail in ("-wal", "-shm"):
        path.with_name(path.name + tail).unlink(missing_ok=True)
    content = damage(path.read_bytes())
    path.write_bytes(content)
    return content


@DAMAGE
def test_damaged_scheduler_history_index_is_rebuilt_from_the_ledger(tmp_path, caplog, damage):
    before = _repository(tmp_path)
    _create_job(before, now=1000.0, name="monitor")
    run_id = _finish_due_run(before, now=1060.0)
    index = before.root / "history.index.v2.sqlite3"
    del before
    content = _break(index, damage)

    started = _repository(tmp_path)

    _maintain_until_complete(started)
    rows, errors = started.history()
    assert errors == [] and [row["run_id"] for row in rows] == [run_id]
    kept = [file for file in index.parent.glob(index.name + ".damaged-*") if not file.name.endswith(("-wal", "-shm", ".lock"))]
    assert [file.read_bytes() for file in kept] == [content]
    assert f"SCHEDULER_HISTORY_INDEX_REBUILT path={index}" in caplog.text


def _kept(index):
    return [file.read_bytes() for file in index.parent.glob(index.name + ".damaged-*")
            if not file.name.endswith(("-wal", "-shm", ".lock"))]


@DAMAGE
def test_damaged_collaboration_index_is_rebuilt_from_the_cases(tmp_path, caplog, damage):
    before = CollaborationStore(tmp_path / "collaboration")
    case = before.open_case({"thread_id": "thread"})
    index = before.history_index.path
    del before
    content = _break(index, damage)

    started = CollaborationStore(tmp_path / "collaboration")

    while not (report := started.backfill_history_index())["complete"]:
        assert not report["errors"]
    assert started.history_index.case_signature(case.case_id) == started._history_signature(case.case_id)
    assert _kept(index) == [content] and f"COLLABORATION_INDEX_REBUILT path={index}" in caplog.text


# 几乎空的小库砍掉后半，打开时读到的页都还在，起步照常，不在打开时重建。
SEEN_AT_OPEN = pytest.mark.parametrize("damage", [_schema_page, _random], ids=["schema_page", "random_bytes"])


@SEEN_AT_OPEN
def test_damaged_subagent_run_index_is_rebuilt_from_the_runs(tmp_path, caplog, damage):
    before = SubAgentManager(tmp_path / "subagents")
    run_id = before.create_run(goal="查资料", thought="", plan=[]).id
    index = before.persistence.run_index.path
    del before
    content = _break(index, damage)

    started = SubAgentManager(tmp_path / "subagents")

    while not (report := started.persistence.run_index.backfill(started.persistence.load))["complete"]:
        assert not report["errors"]
    assert started.persistence.run_index.known_ids([run_id]) == {run_id}
    assert _kept(index) == [content] and f"SUBAGENT_RUN_INDEX_REBUILT path={index}" in caplog.text


def test_two_threads_that_meet_the_same_damaged_run_index_both_go_on(tmp_path):
    before = SubAgentManager(tmp_path / "subagents")
    run_id = before.create_run(goal="查资料", thought="", plan=[]).id
    index = before.persistence.run_index.path
    del before
    _break(index, _random)
    start = threading.Barrier(2)

    def build():
        start.wait(10)
        return SubAgentManager(tmp_path / "subagents")

    with ThreadPoolExecutor(2) as pool:
        first, second = [future.result(60) for future in [pool.submit(build), pool.submit(build)]]

    while not first.persistence.run_index.backfill(first.persistence.load)["complete"]:
        pass
    assert second.persistence.run_index.known_ids([run_id]) == {run_id}


def _note(store, name):
    store.upsert_record(LocalRecordInput(source_type="tool_output", source_id=name, title=name, content="内容 " * 400))
    return store.count_records(source_type="tool_output")


@SEEN_AT_OPEN
def test_a_damaged_store_of_a_person_starts_empty_and_keeps_the_damaged_file(tmp_path, caplog, damage):
    path = tmp_path / "home" / "local_store" / "local.db"
    assert _note(LocalStore(path, _operations_elsewhere=True), "before") == 1
    content = _break(path, damage)

    started = LocalStore(path, _operations_elsewhere=True)

    assert _note(started, "after") == 1, "旧记录在坏文件里，新记录照常写"
    assert _kept(path) == [content] and f"LOCAL_STORE_DAMAGED path={path}" in caplog.text


def test_a_store_without_a_home_holds_the_operation_ledger_and_is_not_emptied(tmp_path):
    path = tmp_path / "local.db"
    _note(LocalStore(path), "before")
    content = _break(path, _random)

    with pytest.raises(sqlite3.DatabaseError):
        LocalStore(path)
    assert path.read_bytes() == content


def test_a_home_without_managed_execution_keeps_its_operation_ledger(tmp_path):
    config = AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home"), execution_mode="local_unmanaged")
    path = SimpleAgent(config, tmp_path).local_store.db_path
    content = _break(path, _random)

    with pytest.raises(sqlite3.DatabaseError):
        SimpleAgent(config, tmp_path)
    assert path.read_bytes() == content and not _kept(path)


def test_the_agent_of_the_administrator_starts_with_a_damaged_store(tmp_path):
    config = AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home"))
    path = SimpleAgent(config, tmp_path).local_store.db_path
    _break(path, _random)

    started = SimpleAgent(config, tmp_path)

    thread = started.conversation_store.threads.get_or_create({
        "canonical_user_id": "u", "channel": "tui", "channel_conversation_id": "c", "channel_user_id": "u", "now": 1.0})
    started.conversation_store.messages.append({"thread_id": thread.thread_id, "role": "user", "content": "你好", "channel": "tui"})
    assert started.local_store.db_path == path and len(_kept(path)) == 1
