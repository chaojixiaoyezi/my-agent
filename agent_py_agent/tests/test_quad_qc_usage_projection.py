"""QC：旧用量库退役只认本线程原账（Q-08）、冷播种按封存段摘要核对映射（Q-07）、投影候选库按增量回收建出（Q-19）。"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing

from agent_py_agent.agent.conversation import owner_usage_index
from agent_py_agent.agent.io import sqlite_recovery
from agent_py_agent.tests.test_s2_9_usage_index_connection_lifetime import _request
from agent_py_agent.tests.test_s8_4_owner_usage_index_merge import _make_legacy, _store


# 函数用途: 本线程没有自己的原账（同目录别的线程有）时，旧库退役在改写投影之前就延期，旧库原样保留。
def test_q08_retirement_without_its_own_ledger_defers_before_touching_the_projection(tmp_path, monkeypatch):
    usage, (sibling, orphan) = _store(tmp_path / "owner", 2)
    try:
        usage.append_once(_request(sibling, 1))
        index = _make_legacy(usage, orphan)
        # 构造旧库时触发的窗口维护可能仍持原账锁，先等它完成再删除原账。
        assert usage.wait_window_sources(10)
        index.source.unlink()
        assert index._projection_rebuild_proof() == {"siblings": True}
        prepared = []

        # 函数用途: 记下投影是否被准备（改写）。
        def prepare(*args, **kwargs):
            prepared.append(args)
            return True

        monkeypatch.setattr(index, "prepare", prepare)
        before = index.legacy_path.read_bytes()
        result = owner_usage_index.migrate_and_retire_legacy_thread_usage_db(index.source, index.thread_id, index)
        assert result == {"status": "deferred", "reason": "coverage_incomplete"}
        assert prepared == [] and index.legacy_path.read_bytes() == before
    finally:
        assert usage.wait_window_sources(10)


# 函数用途: 冷播种时同名同长但摘要不同的封存段、没有摘要的旧映射都撤下从头重放；摘要相同的保留原进度与定位。
def test_q07_seed_replays_same_size_segments_whose_digest_changed(tmp_path):
    usage, [thread_id] = _store(tmp_path / "owner", 1)
    try:
        usage.append_once(_request(thread_id, 1))
        index = usage._index(thread_id)
        same, changed, legacy = "seg-000001.jsonl", "seg-000002.jsonl", "seg-000003.jsonl"
        digest = {name: hashlib.sha256(name.encode()).hexdigest() for name in (same, changed, legacy)}
        carry = {"totals": [], "diagnostics": {}}
        manifest = {"coverage": "complete", "segments": [
            {"file": same, "bytes": 10, "sha256": digest[same], "carry": carry},
            {"file": changed, "bytes": 10, "sha256": "f" * 64, "carry": carry},
            {"file": legacy, "bytes": 10, "sha256": digest[legacy], "carry": carry},
        ]}
        with index._connection() as conn:
            with owner_usage_index.usage_write_transaction(conn):
                for name, recorded in ((same, digest[same]), (changed, digest[changed]), (legacy, None)):
                    conn.execute("INSERT INTO archives(thread_id,file,offset,size,complete,sha256) VALUES (?,?,10,10,1,?)",
                                 (thread_id, name, recorded))
                    conn.execute("INSERT INTO events(thread_id,id,offset,length,digest,file) VALUES (?,?,0,10,'d',?)",
                                 (thread_id, f"event-{name}", name))
                index._seed_archives(conn, manifest, json.dumps([None, None]))
            rows = {row["file"]: (row["offset"], row["complete"], row["sha256"]) for row in conn.execute(
                "SELECT file,offset,complete,sha256 FROM archives WHERE thread_id=?", (thread_id,))}
            located = {row["file"] for row in conn.execute(
                "SELECT file FROM events WHERE thread_id=? AND file!=''", (thread_id,))}
            # 常规封段同样记下清单摘要，供下次冷播种核对。
            index.sealed(conn, {"file": "seg-000004.jsonl", "bytes": 7, "sha256": "e" * 64, "carry": carry})
            sealed = conn.execute("SELECT sha256 FROM archives WHERE thread_id=? AND file='seg-000004.jsonl'",
                                  (thread_id,)).fetchone()
        assert rows == {same: (10, 1, digest[same]), changed: (0, 0, "f" * 64), legacy: (0, 0, digest[legacy])}
        assert located == {same}
        assert tuple(sealed) == ("e" * 64,)
    finally:
        assert usage.wait_window_sources(10)


# 函数用途: 升级前建出的属主用量库打开时补上摘要列，已有映射的摘要为空（按未核验处理）。
def test_q07_existing_owner_database_gains_the_digest_column(tmp_path):
    with closing(sqlite3.connect(tmp_path / "owner_usage.db")) as conn:
        conn.execute("CREATE TABLE archives(thread_id TEXT NOT NULL,file TEXT NOT NULL,offset INTEGER,size INTEGER,"
                     "complete INTEGER,PRIMARY KEY(thread_id,file))")
        conn.execute("INSERT INTO archives VALUES ('thread','seg-000001.jsonl',10,10,1)")
        conn.commit()
        owner_usage_index.ensure_owner_usage_schema(conn)
        assert [row[1] for row in conn.execute("PRAGMA table_info(archives)")][-1] == "sha256"
        assert conn.execute("SELECT offset,complete,sha256 FROM archives").fetchall() == [(10, 1, None)]


# 函数用途: 可重建投影的候选库按增量回收建出，之后建表的投影仍是增量回收（不再永久 auto_vacuum=0）。
def test_q19_projection_candidate_keeps_incremental_auto_vacuum_after_schema_install(tmp_path):
    candidate = tmp_path / "candidate.db"
    sqlite_recovery._build_projection_candidate(candidate)
    with closing(sqlite3.connect(candidate)) as conn:
        assert conn.execute("PRAGMA auto_vacuum").fetchone() == (2,)
        owner_usage_index.ensure_owner_usage_schema(conn)
        assert conn.execute("PRAGMA auto_vacuum").fetchone() == (2,)
