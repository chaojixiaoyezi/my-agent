"""两条正常连接对同一份合成历史分别读与发布；写者固定在两次读取之间提交。"""
from __future__ import annotations

import base64
import errno
import json
import sqlite3
from contextlib import closing, contextmanager, nullcontext
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import observation_index, usage_index
from agent_py_agent.agent.conversation.models import ObservationEvent
from agent_py_agent.agent.conversation.session_list_index import (
    SessionListIndex,
    _RuntimeListTarget,
)
from agent_py_agent.agent.conversation.thread_read_index import ThreadReadIndex
from agent_py_agent.agent.runtime_db.schema import _BASE_RUNTIME_SQL
from agent_py_agent.agent.user_space import kept_files


class ReadConnection(sqlite3.Connection):
    before = None

    def execute(self, statement, args=()):
        if self.before is not None:
            self.before(statement, args)
        return super().execute(statement, args)


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "history.db"
    with closing(sqlite3.connect(path)) as writer, closing(sqlite3.connect(path, factory=ReadConnection)) as reader:
        writer.execute("PRAGMA journal_mode=WAL")
        tables = ("kept_families", "conv_list_meta", "threadlist_entries", "sessiontasklist_entries",
                  "sessiontasklist_artifact_refs", "sessiontasklist_artifact_errors", "sessiontasklist_changes",
                  "conversation_observations", "conversation_observation_acks", "model_usage_events",
                  "model_usage_totals", "model_usage_source_issues")
        for sql in _BASE_RUNTIME_SQL:
            if sql.strip().startswith(tuple(f"CREATE TABLE IF NOT EXISTS {table} (" for table in tables)):
                writer.execute(sql)
            if "CREATE INDEX IF NOT EXISTS idx_model_usage_events_space_time " in sql:
                writer.execute(sql)
        reader.row_factory = sqlite3.Row
        monkeypatch.setattr(kept_files, "_borrow_read_connection", lambda root, scope: nullcontext(reader))
        yield reader, writer


def install_index(index, name, tmp_path, writer, monkeypatch):
    index._rt_info = _RuntimeListTarget(tmp_path, name, "conv", "marker", "records", f"{name}_entries")
    monkeypatch.setattr(index, "_rt_active", lambda: True)
    with writer:
        writer.execute("INSERT INTO kept_families(family,enabled,changes) VALUES ('records',1,0)")
        writer.executemany("INSERT INTO conv_list_meta VALUES (?, 'conv', ?, ?)",
                           [(name, k, v) for k, v in (("complete", "1"), ("directory", "keptdir:1:0:0:0"),
                                                      ("revision", "1"), ("artifact_backfill_complete", "1"))])
    return index


def interleave(reader, writer, marker, publish):
    def before(sql, args):
        if marker in sql:
            reader.before = None
            with writer:
                publish(writer)
    reader.before = before


def test_artifact_candidates_and_errors_agree(db, tmp_path, monkeypatch):
    reader, writer = db
    index = install_index(SessionListIndex(tmp_path, kind="session_task", reader=lambda path: (
        {"metadata": {"result_artifacts": [{"artifact_id": "result"}]}}, None)),
        "sessiontasklist", tmp_path, writer, monkeypatch)
    with writer:
        writer.execute("INSERT INTO sessiontasklist_artifact_errors VALUES ('conv', 'task')")
        writer.execute("INSERT INTO sessiontasklist_entries VALUES ('conv','task',1,'','stamp',1)")

    def repair(conn):
        conn.execute("INSERT INTO sessiontasklist_artifact_refs VALUES ('conv', 'result', 'task')")
        conn.execute("DELETE FROM sessiontasklist_artifact_errors WHERE conv_scope='conv' AND task_path='task'")

    interleave(reader, writer, "SELECT 1 FROM sessiontasklist_artifact_errors", repair)
    result = index.artifact_tasks("result")
    assert (result["coverage"], len(result["items"])) in {("partial", 0), ("complete", 1)}
    assert writer.execute("SELECT count(*) FROM sessiontasklist_artifact_refs").fetchone()[0] == 1


@pytest.mark.parametrize("batch", [False, True])
def test_page_cursor_revision_matches_page_entries(db, tmp_path, monkeypatch, batch):
    reader, writer = db
    index = install_index(SessionListIndex(tmp_path, kind="thread", reader=lambda path: ({"id": path.name}, None)),
                          "threadlist", tmp_path, writer, monkeypatch)
    for name in ("a", "b", "c"):
        (tmp_path / name).write_text("{}")
    with writer:
        writer.executemany("INSERT INTO threadlist_entries VALUES ('conv', ?, ?, '', '', 1)", [("a", 1), ("b", 2)])

    def publish(conn):
        conn.execute("UPDATE conv_list_meta SET value='2' WHERE key='revision'")
        conn.execute("INSERT INTO threadlist_entries VALUES ('conv', 'c', 3, '', '', 1)")

    interleave(reader, writer, "FROM threadlist_entries", publish)
    page = index.first_pages([""], limit=1)[""] if batch else index.page(limit=1)
    revision = json.loads(base64.urlsafe_b64decode(page["next_cursor"]))[1]
    assert (page["items"][0]["id"], revision) in {("b", "1"), ("c", "2")}


def test_changes_head_and_rows_see_same_publication(db, tmp_path, monkeypatch):
    reader, writer = db
    index = install_index(SessionListIndex(tmp_path, kind="session_task", reader=None),
                          "sessiontasklist", tmp_path, writer, monkeypatch)
    with writer:
        writer.executemany("INSERT INTO conv_list_meta VALUES ('sessiontasklist','conv',?,?)",
                           [("task_change_position", "1"), ("task_change_epoch", "epoch"),
                            ("task_change_source", "keptdir:1:0:0:0")])
        writer.execute("INSERT INTO sessiontasklist_changes VALUES ('conv','task',1)")

    def publish(conn):
        conn.execute("UPDATE sessiontasklist_changes SET position=2 WHERE path='task'")
        conn.execute("UPDATE conv_list_meta SET value='2' WHERE key='task_change_position'")

    interleave(reader, writer, "FROM sessiontasklist_changes", publish)
    epoch, head, rows = index.task_change_page("epoch", 0, limit=5)
    assert (epoch, rows) == ("epoch", [(head, "task")])


def test_threads_do_not_report_a_current_directory_as_partial(db, tmp_path, monkeypatch):
    reader, writer = db
    threads = SimpleNamespace(storage=SimpleNamespace(threads_dir=tmp_path))
    index = install_index(ThreadReadIndex(threads), "threadlist", tmp_path, writer, monkeypatch)

    def publish(conn):
        conn.execute("UPDATE kept_families SET changes=1 WHERE family='records'")
        conn.execute("UPDATE conv_list_meta SET value='keptdir:1:0:1:1' WHERE key='directory'")

    interleave(reader, writer, "SELECT changes FROM kept_families", publish)
    assert index.report(limit=2) == ([], [])


def test_window_plan_does_not_bless_a_pending_generation(db, tmp_path):
    reader, writer = db
    space = "conversations/model_usage"
    with writer:
        writer.execute("INSERT INTO kept_families(family,enabled,changes) VALUES (?,1,1)",
                       (usage_index.family_name_for_space(space),))

    def publish(conn):
        conn.execute("UPDATE kept_families SET changes=2")
        conn.execute("INSERT INTO model_usage_source_issues VALUES (?, 'second', 'pending_adoption', 1)", (space,))

    interleave(reader, writer, "SELECT changes, (SELECT COALESCE(MAX(rowid)", publish)
    plan = usage_index.build_window_plan_from_db(tmp_path, space, since=0, until=1)
    assert plan.generation == (1, 0)
    with pytest.raises(ValueError, match="coverage=unknown"):
        usage_index.build_window_plan_from_db(tmp_path, space, since=0, until=1)


@pytest.mark.parametrize("mode", ["handled", "pending"])
def test_exact_observation_ids_are_one_read_in_request_order(db, tmp_path, monkeypatch, mode):
    reader, writer = db
    idx = observation_index.ObservationIndex(SimpleNamespace(root=tmp_path))
    monkeypatch.setattr(idx, "ensure_obs_db_active", lambda: (tmp_path, "conv"))
    monkeypatch.setattr(observation_index, "query_conv_turn_flags",
                        lambda owner, scope, storage: SimpleNamespace(has_unhandled_observations=True))
    with writer:
        for key in ("a", "z"):
            event = ObservationEvent(key, "thread", "record", key, observed_at=1)
            writer.execute("INSERT INTO conversation_observations(conv_scope,observation_id,thread_id,needs_main,"
                           "observed_at,event_json) VALUES ('conv',?,'thread',1,1,?)", (key, json.dumps(event.to_dict())))
    calls = []
    table = "conversation_observation_acks" if mode == "handled" else "conversation_observations"

    def acknowledge_after_first(sql, args):
        if table not in sql:
            return
        calls.append(sql)
        if len(calls) == 2:
            with writer:
                writer.executemany("INSERT INTO conversation_observation_acks VALUES ('conv', ?, 2)", [("a",), ("z",)])
                writer.execute("UPDATE conversation_observations SET handled_at=2 WHERE conv_scope='conv'")

    reader.before = acknowledge_after_first
    ids = ["z", "a", "z"]
    if mode == "handled":
        assert idx.handled(ids) == {}
    else:
        assert [e.observation_id for e in idx.pending(3, thread_id="thread", observation_ids=ids)] == ["z", "a"]
    assert len(calls) == 1
    reader.before = None
    if mode == "handled":
        with writer:
            writer.executemany("INSERT INTO conversation_observation_acks VALUES ('conv', ?, 2)", [("a",), ("z",)])
        assert list(idx.handled(["z", "missing", "a", "z", ""]).items()) == [("z", 2.0), ("a", 2.0)]
    else:
        assert [e.observation_id for e in idx.pending(4, thread_id="thread",
                                                      observation_ids=["a", "missing", "z", "a"])] == ["a", "z"]


def test_summary_coverage_matches_its_total(db, tmp_path):
    reader, writer = db
    space = "conversations/model_usage"
    with writer:
        writer.execute("INSERT INTO model_usage_events VALUES (?, 'sample', 0, 'one','',1,0,x'31')", (space,))
        writer.execute("INSERT INTO model_usage_totals VALUES (?, 'sample','',0,?)",
                       (space, usage_index._dump_state({"event_count": 1})))

    def publish(conn):
        conn.execute("INSERT INTO model_usage_events VALUES (?, 'sample', 1, 'two','',2,0,x'32')", (space,))
        conn.execute("INSERT INTO model_usage_events VALUES (?, 'sample', 2, 'bad','',3,1,x'33')", (space,))
        conn.execute("UPDATE model_usage_totals SET last_offset=1,state=? WHERE space=?",
                     (usage_index._dump_state({"event_count": 2}), space))

    interleave(reader, writer, "SELECT (SELECT byte_offset FROM model_usage_events", publish)
    assert usage_index.read_thread_total(tmp_path, space, "sample") == {"event_count": 1}
    with pytest.raises(usage_index.LegacyUsageConflict, match="malformed_hot_rows"):
        usage_index.read_thread_total(tmp_path, space, "sample")


@contextmanager
def busy_sqlite(path):
    with closing(sqlite3.connect(path)) as holder:
        holder.execute("CREATE TABLE legacy(k INTEGER PRIMARY KEY)")
        holder.execute("BEGIN EXCLUSIVE")
        try:
            yield
        finally:
            holder.rollback()


def test_busy_older_list_is_not_treated_as_an_empty_index(db, tmp_path, monkeypatch):
    _, writer = db
    root = tmp_path / "list"
    root.mkdir()
    index = install_index(SessionListIndex(root, kind="session_task", reader=None),
                          "sessiontasklist", tmp_path, writer, monkeypatch)
    old = kept_files.OlderFiles()
    old_read = old.database
    monkeypatch.setattr(old, "database", lambda path: old_read(path, timeout=0))
    monkeypatch.setattr(kept_files, "active_dir", lambda path: pytest.fail("transient busy started a rebuild"))
    with busy_sqlite(index.path), pytest.raises(sqlite3.OperationalError) as result:
        index._adopt_older_list(writer, True, old)
    assert result.value.sqlite_errorcode == sqlite3.SQLITE_BUSY


def test_busy_older_usage_index_is_not_a_content_conflict(tmp_path):
    path = tmp_path / ".owner-usage-index.sqlite3"
    with busy_sqlite(path), pytest.raises(sqlite3.OperationalError) as result:
        list(usage_index._older_retirements(tmp_path, kept_files.OlderFiles()))
    assert result.value.sqlite_errorcode == sqlite3.SQLITE_BUSY


def test_window_plan_rows_do_not_emit_a_new_generation(db, tmp_path):
    reader, writer = db
    space = "conversations/model_usage"
    with writer:
        writer.execute("INSERT INTO kept_families(family,enabled,changes) VALUES (?,1,1)",
                       (usage_index.family_name_for_space(space),))
        writer.execute("INSERT INTO model_usage_events VALUES (?, 'old',0,'one','',2,0,x'31')", (space,))
    plan = usage_index.build_window_plan_from_db(tmp_path, space, since=0, until=4)

    def publish(conn):
        conn.execute("INSERT INTO model_usage_events VALUES (?, 'new',0,'two','',1,0,x'32')", (space,))

    interleave(reader, writer, "WITH matching AS", publish)
    rows = plan.rows()
    assert next(rows)[0] == "old"
    with pytest.raises(usage_index.UsageSourceChanged, match="coverage=unknown"):
        list(rows)

def test_busy_legacy_usage_switch_keeps_the_history_and_can_resume(tmp_path):
    owner = tmp_path / "home" / "owners" / "local" / "sample"
    directory = owner / "conversations" / "model_usage"
    directory.mkdir(parents=True)
    path = directory / ".owner-usage-index.sqlite3"
    space = "conversations/model_usage"
    with closing(sqlite3.connect(path)) as holder, kept_files.writable_process_scope(True):
        holder.execute("CREATE TABLE legacy_retirements(thread_id, legacy_name, status, event_count, verified_at, files)")
        holder.execute("BEGIN EXCLUSIVE")
        try:
            with pytest.raises(sqlite3.OperationalError) as result:
                usage_index.switch_usage_space(owner, space, directory,
                                                scope_fn=lambda request: (), identity_fn=lambda event: {})
            assert result.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
            assert path.is_file()
        finally:
            holder.rollback()
            kept_files.close_connections(owner, scope="user")
    with kept_files.writable_process_scope(True):
        try:
            usage_index.switch_usage_space(owner, space, directory,
                                            scope_fn=lambda request: (), identity_fn=lambda event: {})
            with kept_files.read_connection(owner, scope="user") as conn:
                assert usage_index.usage_coverage(conn, space) == []
        finally:
            kept_files.close_connections(owner, scope="user")


def test_temporarily_unreadable_legacy_usage_index_preserves_eagain(tmp_path, monkeypatch):
    fault = BlockingIOError(errno.EAGAIN, "legacy usage temporarily busy")

    def temporarily_unavailable(path):
        raise fault

    monkeypatch.setattr(usage_index, "file_stamp", temporarily_unavailable)
    with pytest.raises(BlockingIOError) as result:
        list(usage_index._older_retirements(tmp_path, kept_files.OlderFiles()))
    assert result.value is fault


def test_temporarily_unreadable_legacy_usage_stem_is_not_a_persistent_issue(tmp_path, monkeypatch):
    from agent_py_agent.agent.conversation.store_usage import (
        ModelUsageStore,
        _thread_model_usage_event,
    )

    owner = tmp_path / "home" / "owners" / "local" / "sample"
    directory = owner / "conversations" / "model_usage"
    directory.mkdir(parents=True)
    store = ModelUsageStore(directory, require_thread=lambda tid: tid, update_thread_atomic=None)
    source = store._path("first")
    event = _thread_model_usage_event({
        "thread_id": "first", "event_id": "first-event", "request_id": "r", "source": "main",
        "now": 1.0, "model_calls": {"schema": "model_call_summary.v1", "physical_model_attempt_count": 1},
    })
    body = usage_index.serialize_usage_event_line(event)
    source.write_bytes(body)
    fault = BlockingIOError(errno.EAGAIN, "legacy usage temporarily busy")

    def temporarily_unavailable(*args, **kwargs):
        raise fault

    with kept_files.writable_process_scope(True):
        try:
            with monkeypatch.context() as patch:
                patch.setattr(usage_index, "_iter_validated_stem_rows", temporarily_unavailable)
                with pytest.raises(BlockingIOError) as result:
                    store.summary("first")
                assert result.value is fault
            assert source.read_bytes() == body
            assert store.summary("first")["event_count"] == 1
            with kept_files.read_connection(owner, scope="user") as conn:
                assert usage_index.usage_coverage(conn, "conversations/model_usage") == []
        finally:
            kept_files.close_connections(owner, scope="user")
