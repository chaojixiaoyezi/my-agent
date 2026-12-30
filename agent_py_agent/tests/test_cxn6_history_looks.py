"""同一批的审计投影与历史同生效，导出完成时沿原行号确认。"""
import hashlib
import json
import sqlite3
from contextlib import contextmanager

import pytest

from agent_py_agent.agent.common.step_looks import one_step
from agent_py_agent.agent.gateway_parts import gateway_history_index as history
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.test_hist_question import _other_writer


def _request_id(number):
    return "gwreq-msg-" + hashlib.sha256(str(number).encode()).hexdigest()[:32]


def _seed(index, size):
    with index.connection() as db:
        db.execute("WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i<?) "
                   "INSERT INTO history_publish SELECT 'gwreq-msg-'||lower(hex(randomblob(16))),i FROM n", (size,))
        db.execute("INSERT INTO history(request_id,body,digest,origin,export_path) "
                   "SELECT request_id,json_object('id',request_id,'status','done'),hex(randomblob(32)),"
                   "'live','history_segments/2026-10-12.jsonl' FROM history_publish")
        db.execute("INSERT INTO audit_keys SELECT request_id,CASE WHEN publish_seq%2=0 THEN 'local/main' "
                   "ELSE 'providers/feishu/users/ou_hist_01' END,'thread-1',publish_seq,'done','',"
                   "CASE WHEN publish_seq%2=0 THEN 'chat' ELSE 'feishu' END FROM history_publish")
        index._set_meta(db, "append_seq", size)
        index._set_meta(db, "compat", 0)


def _hold(index, number, *, correction=False):
    key = _request_id(number)
    owner, channel = (("local/main", "chat") if number % 2 == 0 else ("providers/feishu/users/ou_hist_01", "feishu"))
    response = dict(id=key, status="done", ended_at=number + 100000, metadata={"channel": channel},
                    response="已更新" if correction else "已完成", owner_id=owner,
                    thread_id="thread-2" if correction else "thread-1")
    write_json_file_atomic(index.paths.terminal / f"{key}.json", {"id": key, "terminal_response": response})
    index.hold(key)
    return key


@pytest.fixture(params=[4500, 45000])
def batch(request, tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    paths.root.mkdir()
    with kept_files.writable_process_scope():
        try:
            kept_files.enable_gateway_on_startup(paths.root)
            index = history.GatewayHistoryIndex(paths)
            _seed(index, request.param)
            with kept_files.transaction(paths.root):
                keys = [_hold(index, number) for number in range(32)]
            yield index, keys, request.param
        finally:
            kept_files.close_connections(paths.root)


def _waiting(index):
    with kept_files.read_connection(index.paths.root) as db:
        return [row[0] for row in db.execute("SELECT request_id FROM gateway_history_waiting ORDER BY seq")]


def test_audit_once_and_export_by_row(batch, monkeypatch):
    index, keys, size = batch
    with index.connection() as db:
        db.execute("CREATE TRIGGER stop_batch BEFORE INSERT ON audit_keys WHEN NEW.recorded_at=100015 "
                   "BEGIN SELECT RAISE(ABORT,'audit interrupted'); END")
    with pytest.raises(sqlite3.IntegrityError, match="audit interrupted"):
        index.take()
    assert _waiting(index) == keys
    with index.connection() as db:
        assert int(index._meta(db, "append_seq")) == size
        assert db.execute("SELECT MAX(rowid) FROM history").fetchone()[0] == size
        assert db.execute("SELECT COUNT(*) FROM audit_keys WHERE recorded_at>=100000").fetchone()[0] == 0
        db.execute("DROP TRIGGER stop_batch")
    writer = index._writer_connection
    sql = []

    @contextmanager
    def measure():
        with writer() as db:
            db.set_trace_callback(sql.append)
            try:
                yield db
            finally:
                db.set_trace_callback(None)

    with monkeypatch.context() as patch, one_step():
        patch.setattr(index, "_writer_connection", measure)
        index.take()
    assert not _waiting(index)
    with index.connection() as db:
        copied = db.execute("SELECT p.request_id,a.owner_id,a.channel,h.export_pending FROM history_publish p "
                            "JOIN history h USING(request_id) JOIN audit_keys a USING(request_id) "
                            "WHERE p.publish_seq>? ORDER BY p.publish_seq", (size,)).fetchall()
        assert [tuple(row) for row in copied] == [
            (key, "providers/feishu/users/ou_hist_01", "feishu", 0) if i % 2 else (key, "local/main", "chat", 0)
            for i, key in enumerate(keys)]
        # SQLite 对触发器重复报告原句。不同请求的展开值不同，按完整语句去重。
        inserts = {s for s in sql if s.startswith("INSERT") and " INTO audit_keys VALUES " in s}
        replacements = sum("OR REPLACE" in s for s in inserts)
        upgrades = sum("SELECT value FROM meta WHERE key='publish_upgrade_done'" in s for s in sql)
        cleared = [s for s in sql if s.startswith("UPDATE history SET export_pending=0")]
        assert len(cleared) == len(keys)
        searches = sum("USING INDEX" in db.execute("EXPLAIN QUERY PLAN " + s).fetchone()[3] for s in cleared)
        generation = int(index._meta(db, "source_generation"))
    (day,) = (index.paths.root / "history_segments").glob("*.jsonl")
    assert [json.loads(line)["id"] for line in day.read_text().splitlines()] == keys
    for number in (0, 1):
        _hold(index, number, correction=True)
        _hold(index, number, correction=True)
    index.take()
    with index.connection() as db:
        assert int(index._meta(db, "append_seq")) == size + 32
        assert int(index._meta(db, "source_generation")) == generation + 2
        assert db.execute("SELECT COUNT(*) FROM audit_keys WHERE thread_id='thread-2'").fetchone()[0] == 2
        # 一份孤立的旧审计键就足以让整批走原来的替换语义。只看 history 的命中不足以判定。
        db.execute("INSERT INTO audit_keys VALUES (?,'old','old',1,'done','','')", (_request_id(45),))
    with kept_files.transaction(index.paths.root):
        for number in range(32, 64):
            _hold(index, number)
    index.take()
    with index.connection() as db:
        assert int(index._meta(db, "source_generation")) == generation + 3
        assert int(index._meta(db, "append_seq")) == size + 64
        row = db.execute("SELECT owner_id,channel FROM audit_keys WHERE request_id=?", (_request_id(45),)).fetchone()
        assert tuple(row) == ("providers/feishu/users/ou_hist_01", "feishu")
    assert not _waiting(index)
    print(size, "审计写句、旧版上界、导出二级索引、无冲突替换", len(inserts), upgrades, searches, replacements)
    assert (len(inserts), upgrades, searches, replacements) == (1, 0, 0, 0)


def test_full_compat_export_skips_new_offsets(batch, monkeypatch):
    index, keys, size = batch
    legacy = index.paths.history
    with index.connection() as db:
        index._set_meta(db, "compat", 1)

    def enqueue(start, stop):
        with kept_files.transaction(index.paths.root):
            return [_hold(index, number) for number in range(start, stop)]

    expected = keys + enqueue(32, 128)
    index.take()
    assert [json.loads(line)["id"] for line in legacy.read_text().splitlines()] == expected
    daily = enqueue(128, 160)
    ends, measure = [], history._export_file_size

    def observed(path):
        if path == legacy:
            ends.append(path)
        return measure(path)

    with monkeypatch.context() as watch, one_step():
        watch.setattr(history, "_export_file_size", observed)
        index.take()
    rows = [json.loads(line)["id"] for path in sorted((index.paths.root / "history_segments").glob("*.jsonl"))
            for line in path.read_text().splitlines()]
    assert rows == daily
    # 满额只排除新键。旧行更正仍须在原文件内替换，下步也要迁入另一进程换来的文件。
    _hold(index, 0, correction=True)
    enqueue(160, 191)
    with one_step():
        index.take()
    rewritten = [json.loads(line) for line in legacy.read_text().splitlines()]
    assert len(rewritten) == 128 and rewritten[-1]["id"] == keys[0] and rewritten[-1]["response"] == "已更新"
    _other_writer(legacy, b'{"id":"other-writer","status":"done"}\n')
    _hold(index, 191)
    with one_step():
        index.take()
        assert index.get("other-writer")["status"] == "done"
    print(size, "满额兼容文件查尾", len(ends))
    assert not ends
