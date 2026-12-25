"""一句话的检索行先排在本人的运行库里，攒够一组才写检索库；谁来查都查得到刚说过的话。"""

import logging
import sqlite3
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts.logging import RequestIndexRows
from agent_py_agent.agent.local_storage import waiting_rows
from agent_py_agent.agent.local_storage.records import LocalRecordInput, LocalRecordLogInput
from agent_py_agent.agent.local_storage.search import ThreadSearch, search_records_in_thread
from agent_py_agent.agent.local_storage.store import LocalStore
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.schema import runtime_db_path
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.cli import kept_export

KEPT_VIEW = False


@pytest.fixture(params=["owners/local/main", "owners/providers/feishu/users/alice"])
def home(request, tmp_path):
    folder = tmp_path / request.param
    folder.mkdir(parents=True)
    with kept_files.writable_process_scope(True):
        RuntimeRepository(runtime_db_path(folder))
        yield folder
        kept_files.close_connections(folder)


def _store(home, workspace="ws1"):
    return LocalStore(home / f"workspace/runtime/workspaces/{workspace}/local_store/local.db")


def _ask(store, number, answer="在的"):
    rows = RequestIndexRows(SimpleNamespace(local_store=store), f"ask-{number}")
    rows.add(LocalRecordInput("conversation_message", f"t1:user-{number}", "用户", f"问题编号{number}", {"thread_id": "t1"}))
    rows.write(LocalRecordLogInput("gateway_request", f"ask-{number}", f"Gateway ask {number}", f"回答{answer}",
                                   {"status": "done"}, event_type="gateway_request_completed"))


def _waiting(home):
    with sqlite3.connect(runtime_db_path(home)) as conn:
        return conn.execute("SELECT count(*) FROM search_rows_waiting").fetchone()[0]


def _stored(store):
    with sqlite3.connect(store.db_path) as conn:
        return {source: float(when) for source, when in conn.execute("SELECT source_id, updated_at FROM records")}


def test_a_question_waits_and_every_way_of_looking_finds_it(home):
    looks = [
        lambda store: store.search("问题编号1", source_type="conversation_message"),
        lambda store: store.list_recent(limit=5),
        lambda store: [store.get_record(store.make_record_id("gateway_request", "ask-1"))],
        lambda store: store.records_around(store.make_record_id("gateway_request", "ask-1"))[0],
        lambda store: search_records_in_thread(store, "问题编号1", ThreadSearch("t1")),
        lambda store: [True] * store.stats()["record_count"],
    ]
    for position, look in enumerate(looks):
        store = _store(home, f"ws{position}")
        _ask(store, 1)
        assert _stored(store) == {} and _waiting(home) == 1
        assert [hit for hit in look(store) if hit]
        assert set(_stored(store)) == {"t1:user-1", "ask-1"} and _waiting(home) == 0


def test_the_last_question_of_a_group_writes_the_whole_group_once(home, monkeypatch):
    store, writes = _store(home), []
    real = LocalStore.upsert_records
    monkeypatch.setattr(LocalStore, "upsert_records", lambda self, rows: writes.append(len(rows)) or real(self, rows))
    for number in range(1, waiting_rows._GROUP_WRITES_COUNT):
        _ask(store, number)
    assert writes == [] and _waiting(home) == waiting_rows._GROUP_WRITES_COUNT - 1
    _ask(store, waiting_rows._GROUP_WRITES_COUNT)
    # 每次提问两行：提问本身和用户那句话。
    assert writes == [2 * waiting_rows._GROUP_WRITES_COUNT] and _waiting(home) == 0
    assert len(_stored(store)) == 2 * waiting_rows._GROUP_WRITES_COUNT


def test_the_order_and_the_time_are_those_of_the_questions(home, monkeypatch):
    store = _store(home)
    clock = [1000.0]
    monkeypatch.setattr(waiting_rows.time, "time", lambda: clock[0])
    for number in (1, 2, 3):
        _ask(store, number)
        clock[0] += 60
    clock[0] += 86400
    assert [hit.source_id for hit in store.list_recent(limit=3, source_type="gateway_request")] == ["ask-3", "ask-2", "ask-1"]
    assert _stored(store)["ask-1"] == 1000.0 and _stored(store)["ask-3"] == 1120.0
    with sqlite3.connect(store.db_path) as conn:
        assert conn.execute("SELECT min(created_at), max(created_at) FROM events").fetchone() == (1000.0, 1120.0)


def test_a_newer_direct_write_is_not_covered_by_the_waiting_one(home):
    store = _store(home)
    _ask(store, 1, "旧的")
    store.log_record(source_type="gateway_request", source_id="ask-1", title="t", content="新的", metadata={"status": "failed"})
    record = store.get_record(store.make_record_id("gateway_request", "ask-1"))
    assert record.content == "新的" and record.metadata["status"] == "failed"
    assert store.search("问题编号1", source_type="conversation_message")


def test_one_unreadable_entry_does_not_hold_up_the_others(home, caplog):
    store = _store(home)
    _ask(store, 1)
    _ask(store, 2)
    with sqlite3.connect(runtime_db_path(home)) as conn:
        conn.execute("UPDATE search_rows_waiting SET body=? WHERE seq=1", (b"\x00kz1broken",))
    with caplog.at_level(logging.WARNING, logger=waiting_rows.__name__):
        assert store.search("问题编号2", source_type="conversation_message")
    assert "SEARCH_ROWS_UNREADABLE" in caplog.text
    assert set(_stored(store)) == {"t1:user-2", "ask-2"} and _waiting(home) == 0


def test_a_full_disk_leaves_the_search_working_and_the_entries_waiting(home, monkeypatch, caplog):
    store = _store(home)
    _ask(store, 1)
    assert store.search("问题编号1")
    _ask(store, 2)

    def full(_self, _rows):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(LocalStore, "upsert_records", full)
    with caplog.at_level(logging.WARNING, logger="agent_py_agent.agent.local_storage.store"):
        assert store.search("问题编号1", source_type="conversation_message")
    assert "SEARCH_ROWS_STILL_WAITING" in caplog.text and _waiting(home) == 1
    monkeypatch.undo()
    assert store.search("问题编号2", source_type="conversation_message") and _waiting(home) == 0


def test_a_kill_between_the_two_databases_writes_the_group_again_without_doubles(home, monkeypatch):
    store = _store(home)
    _ask(store, 1)
    real = kept_files.transaction

    def killed(*_args, **_options):
        raise KeyboardInterrupt

    monkeypatch.setattr(waiting_rows.kept_files, "transaction", killed)
    with pytest.raises(KeyboardInterrupt):
        store.search("问题编号1")
    assert set(_stored(store)) == {"t1:user-1", "ask-1"} and _waiting(home) == 1
    monkeypatch.setattr(waiting_rows.kept_files, "transaction", real)
    assert len(store.list_recent(limit=9)) == 2 and _waiting(home) == 0


def test_each_workspace_gets_its_own_rows(home):
    first, second = _store(home, "ws1"), _store(home, "ws2")
    _ask(first, 1)
    _ask(second, 2)
    assert [hit.source_id for hit in first.list_recent(limit=9, source_type="gateway_request")] == ["ask-1"]
    assert _waiting(home) == 1
    assert [hit.source_id for hit in second.list_recent(limit=9, source_type="gateway_request")] == ["ask-2"]


def test_the_way_back_writes_everything_and_does_not_bring_back_a_removed_workspace(home):
    store, removed = _store(home, "ws1"), _store(home, "gone")
    _ask(store, 1)
    _ask(removed, 2)
    removed.db_path.rename(removed.db_path.with_name("away.db"))
    assert kept_export.count_person(home)[0] == 2
    kept_export.export_person(home)
    assert set(_stored(store)) == {"t1:user-1", "ask-1"}
    assert not removed.db_path.exists() and _waiting(home) == 0


def test_a_store_outside_a_persons_home_is_written_at_once(tmp_path):
    with kept_files.writable_process_scope(True):
        store = LocalStore(tmp_path / "local.db")
        _ask(store, 1)
    assert set(_stored(store)) == {"t1:user-1", "ask-1"}
