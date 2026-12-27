"""老用户的会话名单、唤醒定位、用量累计都要从几万条旧记录重建：几个读者同时看，结果和一条一条看完全一样。"""
from __future__ import annotations

import json
import threading
import time
from dataclasses import replace

import pytest

from agent_py_agent.agent.common.packed_body import unpack
from agent_py_agent.agent.conversation import ConversationStore, thread_read_index, usage_index
from agent_py_agent.agent.conversation import store_usage as usage
from agent_py_agent.agent.conversation import store_wake_publication as publication
from agent_py_agent.agent.conversation.models import ThreadModelUsageEvent
from agent_py_agent.agent.conversation.session_list_index import SessionListIndex
from agent_py_agent.agent.conversation.thread_read_index import ThreadReadIndex
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.kept_helpers import drop_kept, put_kept

KEPT_VIEW = False


@pytest.fixture
def person(tmp_path, monkeypatch):
    monkeypatch.setattr(kept_files, "_OLDER_PILE_FILES_COUNT", 2)
    monkeypatch.setattr(kept_files, "_ROWS_PER_PILE_COUNT", 2)
    monkeypatch.setattr(kept_files, "_OLDER_PILES_AHEAD_COUNT", 2)
    root = tmp_path / "owners" / "local" / "main"
    root.mkdir(parents=True)
    kept_files.declare_writable_process()
    yield root
    kept_files.close_connections(root, scope="user")


def _rows(conn, sql):
    return [tuple(row) for row in conn.execute(sql)]


def _noting(monkeypatch, owner, name):
    who, native = set(), getattr(owner, name)

    def noted(*args):
        who.add(threading.current_thread().name.rpartition("_")[0])
        return native(*args)

    monkeypatch.setattr(owner, name, noted)
    return who


def test_the_conversation_list_is_rebuilt_side_by_side(person, tmp_path, monkeypatch):
    store = ConversationStore(person / "conversations")
    projects = [tmp_path / f"project-{n}" for n in range(3)]
    for project in projects:
        project.mkdir()
    threads = [store.threads.create(title=f"talk {n}", workspace_root=str(projects[n % 3])) for n in range(14)]
    assert len(store.threads.list(limit=20)) == 14
    index, who = store.threads._get_read_index(), _noting(monkeypatch, ThreadReadIndex, "_rt_look_pile")
    wanted = "SELECT path, sort_at, filter_key, stamp FROM threadlist_entries ORDER BY path"
    with kept_files.transaction(person, scope="user") as conn:
        # 这一条在同一笔事务里刚改过：读者看到的还是旧样子，名单里要的是新样子。
        store.threads.write(replace(threads[3], updated_at=threads[3].updated_at + 500))
        kept = _rows(conn, wanted)
        index._adopt_older_list(conn, True, kept_files.OlderFiles())
        assert _rows(conn, wanted) == kept and len(kept) == 14
    assert "older-files" in who
    assert store.threads.list(limit=20)[-1].thread_id == threads[3].thread_id


def test_the_list_built_in_piles_is_the_one_built_record_by_record(person, monkeypatch):
    """读不懂的、超过列表上限的、库里没有的都在里面：成批建出来的名单和逐条建的一行不差。"""
    store = ConversationStore(person / "conversations")
    threads = [store.threads.create(title=f"talk {n}", workspace_root=str(person)) for n in range(9)]
    put_kept(store.storage.thread_path(threads[1].thread_id), b'{"half": ')
    big = json.loads(kept_files.read(store.storage.thread_path(threads[4].thread_id)))
    big["title"] = "x" * 3000
    put_kept(store.storage.thread_path(threads[4].thread_id), json.dumps(big).encode())
    monkeypatch.setattr(thread_read_index, "_THREAD_LIST_RECORD_BYTES", 2500)
    index = store.threads._get_read_index()

    def rebuilt():
        with kept_files.transaction(person, scope="user") as conn:
            index._adopt_older_list(conn, True, kept_files.OlderFiles())
            return (_rows(conn, "SELECT path, sort_at, filter_key, stamp FROM threadlist_entries ORDER BY path"),
                    _rows(conn, "SELECT key, value FROM conv_list_meta WHERE index_kind='threadlist' AND "
                                "(key IN ('work_visible', 'work_unreadable', 'complete') OR key LIKE 'work:%' "
                                "OR key LIKE 'check:%') ORDER BY key"))

    together = rebuilt()
    monkeypatch.setattr(type(index), "_place_from", lambda *_args: None)
    monkeypatch.setattr(type(index), "_rt_fill", SessionListIndex._rt_fill)
    assert rebuilt() == together
    marks = dict(together[1])
    assert marks[f"work:{threads[1].thread_id}"] == "unreadable" and marks[f"check:{threads[4].thread_id}"] == "1"
    assert len(together[0]) == 9 and marks["work_visible"] == "7"


def _wakes(store, thread, count):
    raised = [store.wakes.raise_signal({
        "thread_id": thread, "urgency": "normal", "reason": "agent_event", "root_task_id": f"task-{n}",
        "dedupe_key": f"key-{n}", "now": 100.0 + n}) for n in range(count)]
    for signal in raised[::3]:
        store.wakes.mark_handled(signal.wake_signal_id)
    return raised


def test_the_wake_locators_are_rebuilt_side_by_side(person, monkeypatch, caplog):
    store = ConversationStore(person / "conversations")
    thread = store.threads.create(title="talk").thread_id
    raised = _wakes(store, thread, 18)
    put_kept(store.storage.wake_dedupe_path(thread, "key-4"), b'{"half": ')
    drop_kept(store.storage.wake_signal_path(raised[7]))
    who = _noting(monkeypatch, publication, "_look_at_sources")

    def rebuilt():
        caplog.clear()
        with pytest.raises(publication.WakeLocatorSourceUnreadableError):
            publication._rebuild_task_index_locked(store.storage)
        with kept_files.read_connection(person, scope="user") as conn:
            located = [_rows(conn, f"SELECT * FROM {table} ORDER BY 1, 2, 3") for table in ("wake_locators", "wake_root_locators")]
        return located, sorted(record.getMessage() for record in caplog.records if record.name == publication.__name__)

    together = rebuilt()
    assert who == {"older-files"}
    monkeypatch.setattr(kept_files, "is_nested_transaction", lambda _root: True)
    assert rebuilt() == together
    assert len(together[1]) == 2 and any(together[0])


def _request(thread, number, breakdown=usage._PURPOSE_SCHEMA):
    calls = number + 1
    return {"thread_id": thread, "event_id": f"event-{number}", "request_id": f"request-{number % 2}", "source": "test", "now": 5.0 + number,
            "model_calls": {"schema": "model_call_summary.v1", "physical_model_attempt_count": calls, "accounted_input_tokens": calls * 3,
                            "output_tokens": calls, "models": ["test-model"], "model_attempt_counts": {"test-model": calls},
                            "purpose_breakdown": {"schema": breakdown, "main": {"call_count": calls}, "own-purpose": {"call_count": 1}},
                            "usage_breakdown": {"provider": {"input_tokens": calls * 3, "output_tokens": calls, "call_count": calls}, "estimated": {}}}}


def _totals(conn):
    return {tuple(row[:3]): json.loads(unpack(row[3])) for row in conn.execute(
        "SELECT thread_id, scope_key, last_offset, state FROM model_usage_totals")}


def test_the_usage_ledgers_arrive_side_by_side_with_their_totals(person, monkeypatch):
    monkeypatch.setattr(kept_files, "_OLDER_REMOVED_AT_ONCE_COUNT", 4)
    store = ConversationStore(person / "conversations")
    names = [store.threads.create(title=f"talk {n}").thread_id for n in range(12)]
    folder = person / "conversations" / "model_usage"
    folder.mkdir(exist_ok=True)
    twice, strange = names[5], names[8]  # 同一笔记了两次；用途那一栏读不懂
    for name in names:
        kinds = ["other"] if name == strange else []
        lines = [json.dumps(usage._thread_model_usage_event(_request(name, n, *kinds)).to_dict()) + "\n" for n in range(5)]
        (folder / f"{name}.jsonl").write_text("".join(lines if name != twice else lines + lines[:1]))
        (folder / f"{name}.jsonl.lock").touch()
    who = _noting(monkeypatch, usage_index, "_totals_of")
    assert store.model_usage.summary(names[0])["event_count"] == 5
    assert who == {"older-files"}
    until = time.monotonic() + 20
    while len(list(folder.glob("*.jsonl"))) > 2 and time.monotonic() < until:
        time.sleep(0.01)
    # 读不懂的两份留在原处、注明原因，别的都接进来了。
    assert {path.stem for path in folder.glob("*.jsonl")} == {twice, strange}
    with kept_files.transaction(person, scope="user") as conn:
        issues = _rows(conn, "SELECT stem, reason FROM model_usage_source_issues")
        assert set(issues) == {(twice, "DataCorruptionError"), (strange, "DataCorruptionError")}
        arrived = _totals(conn)
        assert {key[0] for key in arrived} == set(names) - {twice, strange}
        rows = _rows(conn, "SELECT space, scope_key, byte_offset, raw_line FROM model_usage_events ORDER BY thread_id, byte_offset")
        assert len(rows) == 10 * 5
        conn.execute("DELETE FROM model_usage_totals")
        for space, scope, offset, raw in rows:  # 一笔一笔加，每笔都写回
            usage_index._project_event(conn, space, scope, ThreadModelUsageEvent.from_dict(json.loads(unpack(raw))), offset)
        assert _totals(conn) == arrived
