"""同一写事务里，结算增量和算总数用同一份累计，续读用第一行核对游标。"""
import sqlite3
from contextlib import closing, contextmanager
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import ConversationStore, store_usage, usage_index
from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.test_hist_usage import _home
from agent_py_agent.tests.test_scale_f06 import _request


def _history(space, thread, n):
    offset = 0
    for i in range(n):
        event = store_usage._thread_model_usage_event(_request(thread, f"old-{i}", scope="group"))
        raw = usage_index.serialize_usage_event_line(event)
        key = usage_index.encode_scope_key(store_usage._model_usage_scope(event.to_dict()))
        yield space, thread.thread_id, offset, event.event_id, key, event.created_at, 0, usage_index.pack(raw)
        offset += len(raw)


# 函数用途: 把借出的每条只读连接都接上计数，不管借到的是哪一条。
def _counting(statements):
    borrow = kept_files._borrow_read_connection

    @contextmanager
    def borrowed(*args, **options):
        with borrow(*args, **options) as db:
            db.set_trace_callback(statements.append)
            yield db
    return borrowed


@pytest.mark.parametrize("provider", ["local", "feishu"])
@pytest.mark.parametrize("n", [4500, 45000])
def test_snapshot_and_resume(tmp_path, monkeypatch, provider, n):
    root = _home(tmp_path / "home", provider).owner_home_dir
    with kept_files.writable_process_scope(), sqlite_connection_scope(True):
        store = ConversationStore(root / "conversations")
        thread = store.threads.get_or_create({"canonical_user_id": provider, "channel": provider,
            "channel_conversation_id": "usage", "channel_user_id": provider})
        tid = thread.thread_id
        ledger = store.model_usage
        assert ledger._resolved_space == (root, "conversations/model_usage")
        space = ledger._resolved_space[1]
        usage_index.switch_usage_space(root, space, ledger._directory,
                                       scope_fn=store_usage._model_usage_scope,
                                       identity_fn=store_usage._model_usage_identity_payload)
        with kept_files.transaction(root, scope="user") as db:
            db.executemany("INSERT INTO model_usage_events VALUES(?,?,?,?,?,?,?,?)", _history(space, thread, n))
        assert ledger.summary(tid)["event_count"] == n
        first = ledger.append_snapshot_once(_request(thread, "first", scope="group", count=n + 3))
        assert first.model_calls["physical_model_attempt_count"] == 3
        end = ledger.revision(tid)[2]
        request = _request(thread, "second", scope="group", count=n + 7)
        statements = []
        with kept_files.read_leaf(root, "user") as db:
            db.set_trace_callback(statements.append)
        try:
            second = ledger.append_snapshot_once(request)
            totals = [sql for sql in statements if sql.startswith("SELECT") and
                      ("model_usage_totals" in sql or "ORDER BY byte_offset DESC" in sql)]
            statements.clear()
            # 机器慢时，只读可能借到另一条连接；借到哪条就在哪条上数。
            with monkeypatch.context() as patched:
                patched.setattr(kept_files, "_borrow_read_connection", _counting(statements))
                assert ledger.events_report(tid, after=end) == ([second], [])
            reads = [sql for sql in statements if sql.startswith("SELECT") and "FROM model_usage_events" in sql]
        finally:
            with kept_files.read_leaf(root, "user") as db:
                db.set_trace_callback(None)
        print(provider, n, "累计和尾行", len(totals), "续读", len(reads))
        assert second.model_calls["physical_model_attempt_count"] == 4
        assert ledger.append_snapshot_once(request) == second
        assert ledger.summary(tid)["provider"]["call_count"] == n + 7
        latest = ledger.revision(tid)[2]
        assert ledger.events_report(tid, after=latest) == ([], [])
        with pytest.raises(ValueError, match="boundary"):
            ledger.events_report(tid, after=end + 1)
        with pytest.raises(ValueError, match="exceeds"):
            ledger.events_report(tid, after=latest + 1)
        with closing(sqlite3.connect(kept_files.db_path_for_root(root, "user"))) as peer, peer:
            peer.execute("DELETE FROM model_usage_events WHERE event_id='second'")
        assert ledger.revision(tid)[2] == end
        assert ledger.append_snapshot_once(request) == second
        assert ledger.summary(tid)["event_count"] == n + 2
        # 旧账末尾允许有一条跳过的行。新偏移接在补完的换行符后，累计仍以上一条有效用量为准。
        with kept_files.transaction(root, scope="user") as db:
            db.execute("INSERT INTO model_usage_events VALUES(?,?,?,?,?,?,?,?)",
                       (space, tid, latest, "skip", "", 0, -1, b" "))
        third = ledger.append_snapshot_once(_request(thread, "third", scope="group", count=n + 8))
        assert third.model_calls["physical_model_attempt_count"] == 1
        assert ledger.revision(tid)[1] == latest + 2
        assert ledger.events_report(tid, after=latest) == ([third], [])
        assert ledger.summary(tid)["event_count"] == n + 3
        assert (len(totals), len(reads)) == (2, 1)


@pytest.mark.parametrize("provider", ["local", "feishu"])
@pytest.mark.parametrize("n", [4500, 45000])
def test_append_between_empty_page_and_end_check(tmp_path, provider, n):
    root = _home(tmp_path / "home", provider).owner_home_dir
    path = kept_files.db_path_for_root(root, "user")
    thread = SimpleNamespace(thread_id="thread")
    with kept_files.writable_process_scope(), sqlite_connection_scope(True):
        with kept_files.transaction(root, scope="user") as db:
            db.executemany("INSERT INTO model_usage_events VALUES(?,?,?,?,?,?,?,?)", _history("space", thread, n))
        end = usage_index.query_thread_revision(root, "space", "thread")[2]
        event = store_usage._thread_model_usage_event(_request(thread, "next", scope="group"))
        key = usage_index.encode_scope_key(store_usage._model_usage_scope(event.to_dict()))
        raw = usage_index.serialize_usage_event_line(event)
        order = []

        def read(offset):
            return usage_index.collect_events_report_from_db(
                root, "space", "thread", ledger_path=root / "space" / "thread.jsonl", after=offset)

        with (closing(sqlite3.connect(path)) as peer, kept_files.working_on(root),
              kept_files.readonly_probe_scope(root) as look):
            db = look()

            def append_at_tail(sql):
                if "FROM model_usage_events" in sql:
                    if "ORDER BY byte_offset DESC" in sql:
                        with peer:
                            peer.execute("INSERT INTO model_usage_events VALUES(?,?,?,?,?,?,?,?)",
                                         ("space", "thread", end, "next", key, event.created_at, 0, usage_index.pack(raw)))
                        order.append("commit")
                    else:
                        order.append("page")

            db.set_trace_callback(append_at_tail)
            try:
                assert read(end) == ([], [])
            finally:
                db.set_trace_callback(None)
            assert order == ["page", "commit"]
            assert not db.in_transaction
            assert read(end) == ([event], [])
            with pytest.raises(ValueError, match="boundary"):
                read(end + 1)
            with pytest.raises(ValueError, match="exceeds"):
                read(end + len(raw) + 1)
