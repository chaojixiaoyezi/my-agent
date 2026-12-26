"""同一请求遇到十倍已结历史时，计数核对实际访问与跨进程变化。"""
from __future__ import annotations

import json
import os
import time
from dataclasses import asdict

import pytest

from agent_py_agent.agent.tooling import process_session_store as sessions
from agent_py_agent.agent.tooling.process_scope import ProcessActivationScope
from agent_py_agent.tests.test_background_tick_cheap_checks import _running
from agent_py_agent.tests.test_hist_question import _other_writer


# 函数用途: 把目录移出粗时间片，不用等待或改产品的可信窗口。
def _old(path):
    os.utime(path, (1, 1))


# 函数用途: 在长时间没有新命令后重新准入，模拟旧进程写入、损坏和修复。
@pytest.mark.parametrize("owner", ["local/main", "feishu/person"])
def test_activation_after_idle(tmp_path, monkeypatch, owner):
    counts = []
    metadata = sessions._listed_metadata
    seen = []

    # 函数用途: 把打开正文前做的逐项核对也记在账上。
    def checked(root, name, dir_fd):
        seen.append(name)
        return metadata(root, name, dir_fd)

    monkeypatch.setattr(sessions, "_listed_metadata", checked)
    for n in (1_000, 10_000):
        home = tmp_path / str(n)
        root = sessions.process_session_store_root(home, home)
        root.mkdir(parents=True)
        scope = asdict(ProcessActivationScope(owner, str(home), "sample", "a" * 64))
        template = _running(status="exited", exit_code=0, finished_at=3.,
                            access_scope=dict(owner_id=owner, owner_home=str(home), conversation_id=""),
                            execution_scope=dict(owner_home=str(home), thread_id="", root_task_id="",
                                                 run_id="", attempt_id=""))
        for i in range(n):
            path = root / f"bg-{i}.json"
            path.write_text(json.dumps(dict(template, session_id=path.stem)))
            _old(path)

        # 函数用途: 每问重新构造库对象，激活查询始终在目录锁内。
        def query():
            with sessions.ProcessSessionStore(root).transaction() as txn:
                return [r["session_id"] for r in txn.activation_records(scope)]

        with sessions.ProcessSessionStore(root).transaction():
            _old(root)
        assert query() == []
        seen.clear()
        later = time.time() + 600
        with monkeypatch.context() as later_clock:
            later_clock.setattr(time, "time", lambda: later)
            assert query() == []
        counts.append(len(seen))
        _other_writer(path, b"{")
        with pytest.raises(ValueError, match="目录不可读"):
            query()
        changed = dict(template, session_id=path.stem, activation_scope=scope, stop_requested=True)
        _other_writer(path, json.dumps(changed).encode())
        assert query() == [path.stem]
        _old(root)
        assert query() == [path.stem]
        seen.clear()
        assert query() == [path.stem] and seen == [path.name]
    print("activation", owner, counts)
    assert counts == [0, 0]


# 函数用途: 写入中英文、相同得分和不同范围的记忆，沿正式迁移和分批发布路径建表。
def _memories(path, n):
    from agent_py_agent.agent.memory_store.jsonl import JsonlMemory, MemoryRecord
    from agent_py_agent.agent.memory_store.read_index import MemoryReadIndex

    path.parent.mkdir()
    memory = JsonlMemory(path)
    with path.open("w", encoding="utf-8") as stream:
        for i in range(n):
            project = "project:archive" if i % 5 == 0 else "project:here"
            content = f"past 旧档 {i}"
            if i >= n - 128:
                content = f"蓝天 月 光 apple pear AI a? café {i % 16}"
            fact = MemoryRecord("user", content, kind="fact", entry_id=f"m-{i}",
                                attributes={"scope_type": "project", "scope_key": project,
                                            "subject_key": f"k-{n - i}"})
            stream.write(fact.to_json() + "\n")
    memory.migrate_tiers()
    for _ in range(n // 1000 + 1):
        if memory.rebuild_read_index()["status"] == "complete":
            break
    index = MemoryReadIndex(path)
    assert index.coverage()["indexed_records"] == n
    return index


# 函数用途: 保留旧版检索的排序、过滤和拼接次序，独立核对每个候选身份。
def _original_window(conn, paths, query, scopes, limit, semantic):
    from agent_py_agent.agent.common.text_norm import fold_key
    from agent_py_agent.agent.retrieval.lexical import tokenize

    text = fold_key(query)
    terms = list(dict.fromkeys(["z" + token.encode().hex() for token in tokenize(text)]
                               + [t for t in (text, *text.split()) if len(t) >= 3]))[:64]
    filters = (" AND (e.expires_at IS NULL OR e.expires_at=0 OR e.expires_at>?)"
               " AND e.segment_path IN (SELECT value FROM json_each(?))")
    params = [time.time(), paths]
    if scopes is not None:
        filters += (" AND (e.scope_type,e.scope_key) IN (SELECT json_extract(value,'$[0]'),"
                    "json_extract(value,'$[1]') FROM json_each(?))")
        params.append(json.dumps(sorted(scopes)))
    params.append(limit + 1)
    if terms:
        expr = " OR ".join('"' + term.replace('"', '""') + '"' for term in terms)
        order = " ORDER BY +f.rank LIMIT ?" if scopes is not None else " ORDER BY rank LIMIT ?"
        rows = conn.execute("SELECT e.id FROM entries_fts f JOIN entries e ON e.rowid=f.rowid "
                            "WHERE entries_fts MATCH ?" + filters + order, (expr, *params)).fetchall()
    else:
        rows = conn.execute("SELECT e.id FROM entries e WHERE instr(e.search_text,?)>0"
                            + filters + " ORDER BY e.id LIMIT ?", (text, *params)).fetchall()
    recent = conn.execute("SELECT e.id FROM entries e WHERE 1=1" + filters + " ORDER BY e.rowid DESC LIMIT ?",
                          params).fetchall() if semantic else []
    return list(dict.fromkeys(r[0] for r in rows[:limit] + recent[:limit])), len(rows) > limit, len(recent) > limit


# 函数用途: 比较五十问的词面和语义窗口，计数时单独观察无命中但要取最新语义候选的请求。
def test_memory_window(tmp_path, monkeypatch):
    from contextlib import closing

    from agent_py_agent.agent.memory_store import read_index

    scopes = frozenset({("project", "project:here")})
    questions = ["月", "光", "蓝天", "a", "AI", "pear", "apple", "café", "9+4?", "absolutely_missing",
                 "?", "", "旧档", "past", "库存", "蓝天 apple", "!", "ai?", "ＡＩ", 'a"b']
    questions.extend(f"蓝天 {i}" for i in range(15))
    questions.extend(f"PEAR {i}" for i in range(15))
    assert len(set(questions)) == 50
    work = []
    for n in (2_000, 20_000):
        index = _memories(tmp_path / str(n) / "memory.jsonl", n)
        paths = json.dumps([read_index._segment_key(seg) for seg in index.store.manifest()["segments"]])
        statements, steps, starts = [], [0], []
        connect = index._connect

        # 函数用途: 保留实际检索语句和虚拟机工作量，避免时间波动。
        def measured():
            conn = connect()
            conn.set_progress_handler(lambda: steps.__setitem__(0, steps[0] + 1), 1)
            # 函数用途: 区分全文索引自身的分段寻址与取最新语义候选的代价。
            def trace(sql):
                statements.append(sql)
                if "ORDER BY e.rowid DESC LIMIT" in sql:
                    starts.append(steps[0])

            conn.set_trace_callback(trace)
            return conn

        with monkeypatch.context() as watch:
            watch.setattr(index, "_connect", measured)
            rows, _ = index.query("absolutely_missing", scopes=scopes, include_semantic=True)
            assert len(rows) == 64
            work.append(steps[0] - starts[0])
            print("memory total VM", n, steps[0])
        with closing(connect()) as conn:
            assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='sqlite_stat1'").fetchone()
            for sql in statements:
                if sql.startswith("SELECT") and " FROM entries" in sql:
                    plan = [r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql)]
                    print("memory plan", n, plan)
                    if "entries_fts MATCH" in sql:
                        assert "VIRTUAL TABLE INDEX" in plan[0] and "INTEGER PRIMARY KEY" in plan[1]
            for i, query in enumerate(questions):
                selected = (scopes, None, scopes | {("project", "project:archive")}, list(scopes) * 2)[i % 4]
                semantic = bool((i + i // 4) % 2)
                expected = _original_window(conn, paths, query, selected, 31, semantic)
                rows, coverage = index.query(query, limit=31, scopes=selected, include_semantic=semantic)
                actual = ([r["id"] for r in rows], coverage["result_truncated"],
                          coverage.get("semantic_window_truncated", False))
                assert actual == expected, (query, actual, expected)
        # 旧版的水位兼容，库内还没有按范围倒读的索引，过期行和脱代分片都不能占名额。
        with closing(index._connect(write=True)) as conn, conn:
            conn.execute("DROP INDEX IF EXISTS entries_scope_recent")
            conn.execute("UPDATE entries SET expires_at=1 WHERE rowid=(SELECT max(rowid) FROM entries)")
            conn.execute("UPDATE entries SET segment_path='old' WHERE rowid=(SELECT max(rowid)-1 FROM entries)")
            expected = _original_window(conn, paths, "光", scopes, 31, True)
        rows, report = read_index.MemoryReadIndex(index.store.path).query(
            "光", limit=31, scopes=scopes, include_semantic=True)
        assert ([r["id"] for r in rows], report["result_truncated"],
                report["semantic_window_truncated"]) == expected
    print("memory 50 queries identical, VM", work)
    assert work[1] <= work[0] + 500


# 函数用途: 针对旧版大绑定文件，确保一次通知只查覆盖索引，不读取排在正文后面的字段。
@pytest.mark.parametrize("kind", ["local", "feishu"])
def test_notice_version(tmp_path, kind):
    import subprocess
    import sys

    from agent_py_agent.agent.conversation.store import ConversationStore
    from agent_py_agent.agent.gateway_parts import http_handlers as handlers
    from agent_py_agent.agent.user_space import kept_files
    from agent_py_agent.tests.test_asset_usage_store import _owners

    probes = []
    for n in (5_000, 50_000):
        root = _owners(tmp_path / str(n))[kind].owner_home_dir
        store = ConversationStore(root / "conversations", initialize=False)
        path = store.storage.bindings_path
        body = json.dumps({f"key-{i}": f"thread-{i}" for i in range(n)}).encode()
        try:
            with kept_files.writable_process_scope():
                kept_files.write(path, body, mtime_ns=17)
                first = handlers._capture_notice_path_stamps((path,))
                with kept_files.transaction(root, scope="user") as conn:
                    statements = []
                    conn.set_trace_callback(statements.append)
                    try:
                        assert first is not None and first == handlers._capture_notice_path_stamps((path,))
                    finally:
                        conn.set_trace_callback(None)
                    plans = [r[3] for sql in statements if "kept_files" in sql
                             for r in conn.execute("EXPLAIN QUERY PLAN " + sql)]
                    assert plans
                    print("notice plan", kind, n, plans)
                    probes.append(sum("kept_files" in row and "COVERING" not in row for row in plans))
                subprocess.run([sys.executable, "-B", "-c", """
from pathlib import Path
import sys
from agent_py_agent.agent.user_space import kept_files
with kept_files.writable_process_scope():
    kept_files.write(Path(sys.argv[1]), sys.stdin.buffer.read(), mtime_ns=17)
""", str(path)], input=body.replace(b"thread-1", b"thread-2"), check=True)
                second = handlers._capture_notice_path_stamps((path,))
                assert second is not None and second != first
                kept_files.remove(path)
                assert handlers._capture_notice_path_stamps((path,)) != second
        finally:
            kept_files.close_connections(root)
    assert probes == [0, 0]


# 函数用途: 同一个根底下有大量非直属历史，查直属子代理不能再展开孙辈的正文。
def test_notice_tree(tmp_path, monkeypatch):
    from agent_py_agent.agent.local_storage import control_plane
    from agent_py_agent.agent.local_storage.control_plane_models import AgentRunRecord
    from agent_py_agent.agent.local_storage.store import LocalStore
    from agent_py_agent.tests.test_s4_5n_notices_verified_read_cache import _ids

    decoded = []
    original = control_plane.agent_run_from_row

    # 函数用途: 记录曾经为通知读取的完整子代理数。
    def read(row):
        decoded.append(row["run_id"])
        return original(row)

    counts = []
    for n in (1_000, 10_000):
        store = LocalStore(tmp_path / str(n) / "local_store" / "local.db")
        with store._connection() as conn:
            conn.executemany(control_plane.AGENT_RUN_UPSERT_SQL, (
                control_plane._run_values(AgentRunRecord(
                    run_id=f"deep-{i}", root_task_id="task", parent_run_id="child", depth=2, status="DONE",
                )) for i in range(n)))
            conn.commit()
        child = AgentRunRecord(run_id="child", root_task_id="task", parent_run_id="task", depth=1)
        store.upsert_agent_run(child)
        decoded.clear()
        with monkeypatch.context() as watch:
            watch.setattr(control_plane, "agent_run_from_row", read)
            assert _ids(store, {"task"}) == ["child"]
        counts.append(len(decoded))
        store.upsert_agent_run(AgentRunRecord(run_id="next", root_task_id="task", parent_run_id="task", depth=1))
        assert set(_ids(LocalStore(store.db_path), {"task"})) == {"child", "next"}
    print("notice decoded", counts)
    assert max(counts) <= 1


# 函数用途: 按真实自学目录写活动正文、不可变版本和注册表，保留同名历史版本。
def _learned(home, n):
    from agent_py_agent.agent.capability.skill_learning_store import (
        LearnedSkill,
        SkillLearningRegistry,
        SkillLearningStore,
    )
    from agent_py_agent.agent.capability.skill_snapshot import skill_content_sha256

    store = SkillLearningStore.for_home(home)
    skills = {}
    for i in range(n):
        name = f"manual-{i}"
        body = f"---\nname: {name}\ndescription: 旧记录\n---\n逐条核对。\n"
        skills[name] = LearnedSkill(name, 2, skill_content_sha256(body), "2025", "2026", revision=2)
        for path in (store.skill_path(name, record=skills[name]), store.versions_dir / name / "v2.md"):
            path.parent.mkdir(parents=True)
            path.write_text(body)
            _old(path)
        (path.parent / "v1.md").write_text("过去的版本")
        _old(path.parent)
        _old(store.learned_root / name)
    with store.state_lock():
        store.save_registry(SkillLearningRegistry(skills=skills))
    for path in (store.learned_root, store.skills_root, store.registry_path, store.versions_dir):
        _old(path)
    return store


# 函数用途: 分开计入每步首次核验和同一步的二次发现，下步看见其他进程直接改的深层正文。
def test_learned_step(tmp_path, monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace

    from agent_py_agent.agent.capability import skill_service
    from agent_py_agent.agent.common import step_looks
    from agent_py_agent.agent.user_space import kept_files

    first, repeated, visits = [], [], []
    lstat = Path.lstat

    # 函数用途: 用真实路径核对两个签名函数的总次数。
    def counted(path):
        visits.append(path)
        return lstat(path)

    for n in (200, 2_000):
        owner = tmp_path / str(n)
        home = SimpleNamespace(owner_home_dir=owner, owner_skill_learning_dir=owner / "learning",
                               shared_skills_dir=owner / "shared", shared_builtin_dir=owner / "builtin")
        policy = SimpleNamespace(owner_id="local/main", skills_enabled=True, enabled_skill_sources=("owner",),
                                 disabled_skills=(), enabled_shared_skills=())
        store = _learned(home, n)
        service = skill_service.SkillsService(home_paths=home, workspace_root=owner, policy_provider=lambda: policy)
        with kept_files.writable_process_scope():
            kept_files._user_repo(owner, writable=True)
            warm = service.snapshot_for(primary_workspace_root=owner)
            assert len(warm.entries) == n
            # 大根的冷发现会把根本身从有界目录表逐出，按真实入口再取一次。
            assert service.snapshot_for(primary_workspace_root=owner) is warm
        with step_looks.one_step(), monkeypatch.context() as watch:
            watch.setattr(Path, "lstat", counted)
            visits.clear()
            assert service.snapshot_for(primary_workspace_root=owner) is warm
            first.append(len(visits))
            visits.clear()
            assert service.snapshot_for(primary_workspace_root=owner) is warm
            repeated.append(len(visits))
        name = f"manual-{n - 1}"
        changed = store.learned_root / name / "SKILL.md"
        _other_writer(changed, changed.read_bytes().replace("旧记录".encode(), "新记录".encode()))
        with step_looks.one_step():
            assert service.snapshot_for(primary_workspace_root=owner).resolve(name).description == "新记录"
        damaged = store.versions_dir / "manual-0" / "v2.md"
        damaged.write_bytes(b"\xff")
        with step_looks.one_step():
            assert not service.snapshot_for(primary_workspace_root=owner).resolve("manual-0").frozen_path
    print("skill step first", first, "repeat", repeated)
    assert max(repeated) <= 20
    if hasattr(os, "O_NOFOLLOW_ANY"):
        assert max(first) <= 20


# 函数用途: 两个渠道各从已有运行库正常记账，统计独立打开、事务、扩展索引和重复回执。
@pytest.mark.parametrize("owner", ["local/main", "feishu/person"])
def test_call_writer(tmp_path, monkeypatch, owner):
    from contextlib import contextmanager
    from dataclasses import replace
    from types import SimpleNamespace

    from agent_py_agent.agent.agent_core.model import llm_metrics
    from agent_py_agent.agent.contracts.model_call_ledger import ModelCallRecord
    from agent_py_agent.agent.io import sqlite_pool
    from agent_py_agent.agent.runtime_db.schema import parked_runtime_connection_reuse
    from agent_py_agent.agent.user_space import kept_files

    counts = []
    record = ModelCallRecord(call_id="new", backend="echo", model="m", input_tokens=2, accounted_input_tokens=2, output_tokens=4,
                             status="finished", started_at=100., finished_at=102.)
    for n in (5_000, 50_000):
        home = tmp_path / str(n) / owner
        home.mkdir(parents=True)
        config = SimpleNamespace(llm_call_records_enabled=True, llm_call_records_max_rows=n * 2)
        agent = SimpleNamespace(config=config, home_paths=SimpleNamespace(owner_id=owner, owner_home_dir=home))
        repo = kept_files._user_repo(home, writable=True)
        with repo.transaction() as conn:
            conn.executemany(
                "INSERT INTO llm_call_records(record_id,call_id,owner_id,status,started_at,created_at,metadata_json) "
                "VALUES(?,?,?,'completed',0,?,'{')", ((str(i), str(i), owner, i) for i in range(n)),
            )
        statements, opens = [], []
        connect = sqlite_pool.open_budgeted_sqlite

        # 函数用途: 额外连接也跟踪提交，避免只统计运行库借用。
        def tracked(path, *, timeout):
            db = connect(path, timeout=timeout)
            opens.append(str(path))
            db.set_trace_callback(statements.append)
            return db

        database = llm_metrics._record_database

        # 函数用途: 从实际借用的连接取得提交事件。
        @contextmanager
        def observed(root):
            with database(root) as conn:
                conn.set_trace_callback(statements.append)
                yield conn

        with parked_runtime_connection_reuse():
            with repo._runtime_connection() as conn:
                assert not conn.in_transaction
            with monkeypatch.context() as watch:
                watch.setattr(sqlite_pool, "open_budgeted_sqlite", tracked)
                watch.setattr(llm_metrics, "_record_database", observed)
                sink = llm_metrics.make_record_sink(agent)
                for call in (record, record, replace(record, call_id="second")):
                    sink(call)
            with repo._runtime_connection() as conn:
                conn.set_trace_callback(None)
                rows = conn.execute("SELECT call_id,input_tokens,output_tokens FROM llm_call_records "
                                    "WHERE owner_id=? AND call_id IN ('new','second') ORDER BY call_id", (owner,))
                assert list(map(tuple, rows)) == [("new", 2, 4), ("second", 2, 4)]
                plan = conn.execute("EXPLAIN QUERY PLAN SELECT record_id FROM llm_call_records WHERE owner_id=? "
                                    "ORDER BY created_at DESC,record_id DESC LIMIT 1", (owner,))
                print("model plan", [r[3] for r in plan])
        counts.append((len(opens), sum(sql.startswith("CREATE ") for sql in statements),
                       sum(sql.startswith("COMMIT") for sql in statements)))
    print("model open ddl commit", owner, counts)
    assert counts == [(0, 0, 3)] * 2


# 函数用途: 十倍其他线程的恢复事件不应增加当前主轮和同线程子轮交接的查询成本。
def test_pending_recovery(tmp_path):
    import subprocess
    import sys
    from contextlib import nullcontext
    from types import SimpleNamespace

    from agent_py_agent.agent.agent_core.runtime_mixin import _pending_foreground_recovery_attempts
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
    from agent_py_agent.tests.test_hist_question import _finished_runs, _runtime_db, _sql_work

    counts = []
    current = {"agent_run_id": "ar-2"}
    params = SimpleNamespace(task_attributes={"conversation_thread_id": "thread-2"})
    for n in (5_000, 50_000):
        path = tmp_path / f"{n}.db"
        with _runtime_db(path) as (_, conn):
            _finished_runs(conn, n)
            conn.execute("UPDATE tasks SET thread_id='thread-2' WHERE task_id IN ('task-3','task-4','task-5')")
            conn.execute("UPDATE agent_runs SET parent_agent_run_id='ar-2' WHERE agent_run_id IN ('ar-3','ar-4','ar-5')")
            conn.execute(
                """INSERT INTO runtime_events(event_id,event_type,attempt_id,agent_run_id,payload_json,created_at)
                   SELECT 'e-'||rowid,'attempt_recovered',current_attempt_id,agent_run_id,
                          json_object('operator','foreground-user-turn','recovery_target','child_agent_run',
                          'thread_id',CASE WHEN rowid IN (3,4) THEN 'thread-2' ELSE 'thread-'||rowid END),created_at
                   FROM agent_runs ORDER BY -rowid"""
            )
            conn.execute(
                """INSERT INTO runtime_events(event_id,event_type,attempt_id,agent_run_id,created_at)
                   SELECT 'd-'||rowid,'foreground_recovery_notice_delivered',current_attempt_id,agent_run_id,created_at
                   FROM agent_runs WHERE rowid NOT IN (2,3,5)"""
            )
            conn.commit()
            view = SimpleNamespace(_runtime_connection=lambda: nullcontext(conn))
            with _sql_work(conn) as work:
                assert _pending_foreground_recovery_attempts(view, current, params) == ("at-3", "at-2")
            counts.append(work[0])
            conn.execute("UPDATE runtime_events SET payload_json='{' WHERE event_id='e-4'")
            conn.commit()
            subprocess.run([sys.executable, "-I", "-c", """
import sqlite3, sys
from contextlib import closing
with closing(sqlite3.connect(sys.argv[1])) as conn, conn:
    conn.execute("INSERT INTO runtime_events(event_id,event_type,attempt_id,agent_run_id,created_at) "
                 "VALUES('other','foreground_recovery_notice_delivered','at-3','ar-3',0)")
""", str(path)], check=True)
    print("foreground recovery", counts)
    for n in (5_000, 50_000):
        repo = RuntimeRepository(tmp_path / f"{n}.db")
        assert _pending_foreground_recovery_attempts(repo, current, params) == ("at-2",)
    assert counts[1] <= counts[0] + 15


# 函数用途: 在可写宿主上实际刷新旧目录，既计展示页叶子访问也计目录打开，再跨进程原地写和替换。
@pytest.mark.parametrize("provider", ["local", "feishu"])
@pytest.mark.parametrize("kind", ["script", "monitor"])
def test_background_assets(tmp_path, monkeypatch, provider, kind):
    from unittest.mock import patch

    from agent_py_agent.agent.user_space import kept_files
    from agent_py_agent.tests.test_hist_usage import _assets, _external_edit, _home, _refresh

    counts = []
    for n in (200, 2_000):
        root = _home(tmp_path / str(n), provider).owner_home_dir
        directory = _assets(root, kind, n)
        with kept_files.writable_process_scope(), monkeypatch.context() as later:
            kept_files._user_repo(root, writable=True)
            wall = time.time() + 600
            later.setattr(time, "time", lambda: wall)
            warm = _refresh(root, kind)
            assert len(warm) == min(n, 256)
            with (patch.object(os, "lstat", wraps=os.lstat) as links, patch.object(os, "stat", wraps=os.stat) as stats,
                  patch.object(os, "fstat", wraps=os.fstat) as fstats, patch.object(os, "open", wraps=os.open) as opens):
                assert _refresh(root, kind) == warm
            counts.append((links.call_count, stats.call_count, fstats.call_count, opens.call_count))
            for index, atomic in ((-1, False), (1, True)):
                name = warm[index]["id"]
                path = directory / (name + ".json") if kind == "monitor" else directory / name / "script.json"
                _external_edit(path, "new000000", atomic)
                assert _refresh(root, kind)[index]["name"] == "new000000"
    print("catalog", provider, kind, counts)
    if hasattr(os, "O_NOFOLLOW_ANY"):
        assert max(map(sum, counts)) <= 25
