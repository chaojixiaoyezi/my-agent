"""比较相同操作在十倍已结历史下的工作量。"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from types import SimpleNamespace

from agent_py_agent.agent.agent_core.model import llm_metrics
from agent_py_agent.agent.contracts.model_call_ledger import ModelCallRecord

# 直接观察磁盘上的旧文件，和接管后的数据库记录分开核对。
KEPT_VIEW = False


# 函数用途: 用 SQLite 虚拟机指令数衡量扫描工作，避开系统页缓存和机器负载。
@contextmanager
def _sql_work(conn: sqlite3.Connection):
    work = [0]
    statements = []

    # 函数用途: 只计数，不打断被测操作。
    def tick():
        work[0] += 1
        return 0

    conn.set_trace_callback(statements.append)
    conn.set_progress_handler(tick, 1)
    try:
        yield work
    finally:
        conn.set_progress_handler(None, 0)
        conn.set_trace_callback(None)
        for sql in statements:
            if sql.lstrip().upper().startswith(("SELECT", "WITH", "DELETE", "INSERT")):
                print("PLAN", [r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql)])


# 函数用途: 对照两次相同操作的工作量，并保留报告所需的原始数字。
def _bounded(place, counts, slack=0):
    print(place, counts)
    assert counts[1] <= counts[0] + slack


# 函数用途: 通过真实写入口核对普通新增、重复回执、整批清理与小限额。
def test_model_record_boundary(tmp_path, monkeypatch):
    database = llm_metrics._record_database
    counts = []
    duplicate = []

    # 函数用途: 只统计写入交易，排除建表和造数。
    @contextmanager
    def measured(home):
        with database(home) as conn, _sql_work(conn) as work:
            yield conn
            measured.steps = work[0]

    monkeypatch.setattr(llm_metrics, "_record_database", measured)
    record = ModelCallRecord(call_id="new", backend="echo", model="m", input_tokens=2,
                             status="finished", started_at=100., finished_at=102.)
    for n in (5_000, 50_000):
        root = tmp_path / str(n)
        config = SimpleNamespace(llm_call_records_enabled=True, llm_call_records_max_rows=n)
        agent = SimpleNamespace(config=config, home_paths=SimpleNamespace(owner_id="local/main", owner_home_dir=root))
        with database(root) as conn:
            conn.executemany(
                "INSERT INTO llm_call_records(record_id,call_id,owner_id,status,started_at,created_at) "
                "VALUES(?,?,'local/main','completed',0,?)", ((str(i), str(i), i) for i in range(n)),
            )
        llm_metrics.make_record_sink(agent)(record)
        counts.append(measured.steps)
        llm_metrics.make_record_sink(agent)(record)
        duplicate.append(measured.steps)
    print("model insert", counts, "duplicate", duplicate)
    assert counts[1] <= counts[0] + 30 and duplicate[1] <= duplicate[0] + 30
    with database(root) as conn:
        assert conn.execute("SELECT count(*) FROM llm_call_records").fetchone()[0] == n + 1
        stride = n // 100 + 1
        conn.execute("UPDATE llm_call_records SET rowid=? WHERE call_id='new'", ((n // stride + 1) * stride - 1,))
    from dataclasses import replace

    llm_metrics.make_record_sink(agent)(replace(record, call_id="boundary"))
    with database(root) as conn:
        assert conn.execute("SELECT count(*) FROM llm_call_records").fetchone()[0] == n
        conn.execute("DELETE FROM llm_call_records WHERE rowid < ?", (n - 10,))
    config.llm_call_records_max_rows = 3
    llm_metrics.make_record_sink(agent)(replace(record, call_id="boundary"))
    with database(root) as conn:
        assert conn.execute("SELECT count(*) FROM llm_call_records").fetchone()[0] > 3
    llm_metrics.make_record_sink(agent)(replace(record, call_id="small"))
    with database(root) as conn:
        assert conn.execute("SELECT count(*) FROM llm_call_records").fetchone()[0] == 3
    config.llm_call_records_max_rows = 0
    llm_metrics.make_record_sink(agent)(replace(record, call_id="unlimited"))
    with database(root) as conn:
        assert conn.execute("SELECT count(*) FROM llm_call_records").fetchone()[0] == 4


# 函数用途: 原子发布一个已有目录内的新文件，模拟另一进程的旧版写入。
def _other_writer(path, content):
    import subprocess
    import sys

    subprocess.run([sys.executable, "-I", "-c",
                    "import sys, pathlib; p=pathlib.Path(sys.argv[1]); t=p.with_suffix('.tmp'); "
                    "t.write_bytes(sys.stdin.buffer.read()); t.replace(p)", str(path)],
                   input=content, check=True)


# 函数用途: 验证重复准入跳过已结清的命令，同代未确认停止仍要阻断准入。
def test_activation_records(tmp_path, monkeypatch):
    import json
    import os
    from dataclasses import asdict

    import pytest

    from agent_py_agent.agent import plugin_runtime
    from agent_py_agent.agent.tooling import process_session_store as sessions
    from agent_py_agent.agent.tooling.process_scope import ProcessActivationScope

    read = sessions.read_process_record
    metadata = sessions._listed_metadata
    events = []

    # 函数用途: 统计逐文件正文读取。
    def counted(root, session_id):
        events.append(session_id)
        return read(root, session_id)

    # 函数用途: 把逐文件核验也算入总成本。
    def stat_entry(root, name, dir_fd):
        events.append(name)
        return metadata(root, name, dir_fd)

    monkeypatch.setattr(sessions, "read_process_record", counted)
    monkeypatch.setattr(sessions, "_listed_metadata", stat_entry)
    monkeypatch.setattr(plugin_runtime, "_plugin_process_instance_gone", lambda pid, birth: False)
    counts = []
    require = plugin_runtime.PluginMCPClient.require_settled_previous_resources
    for n in (200, 2_000):
        home = tmp_path / str(n) / "home"
        home.mkdir(parents=True)
        scope = ProcessActivationScope("local/main", str(home), "sample", "a" * 64)
        owner = SimpleNamespace(home_dir=home)
        client = SimpleNamespace(activation_ref=SimpleNamespace(owner=lambda: owner, scope=scope))
        root = sessions.process_session_store_root(home, home)
        root.mkdir(parents=True)
        record = dict(schema="managed_process_session.v3", activation_scope=None, completion_target={},
                      access_scope=dict(owner_id=scope.owner_id, owner_home=str(home), conversation_id=""),
                      execution_scope=dict(owner_home=str(home), thread_id="", root_task_id="", run_id="", attempt_id=""),
                      launcher_pid=40001, launcher_birth_token="proc:50001", pid=40002, pid_birth_token="proc:50002",
                      child_pid=0, child_pid_birth_token="", revision=0, stop_requested=False, handoff_confirmed=False,
                      child_launch_started=False, reserved_at=1., started_at=2., status="not_started", finished_at=3.,
                      exit_code=None, command="echo", cwd=str(home), output_file="", host_state_file="",
                      completion_notice_id="")
        for i in range(n):
            path = root / f"bg-{i}.json"
            path.write_text(json.dumps(dict(record, session_id=path.stem)))
            os.utime(path, (1, 1))
        with sessions.ProcessSessionStore(root).transaction():
            os.utime(root, (1, 1))
        require(client)
        events.clear()
        require(client)
        counts.append(len(events))

        path = root / "bg-new.json"
        _other_writer(path, b"{")
        with pytest.raises(ValueError, match="目录不可读"):
            require(client)
        changed = dict(record, session_id=path.stem, activation_scope=asdict(scope), stop_requested=True)
        _other_writer(path, json.dumps(changed).encode())
        os.utime(path, (2, 2))
        os.utime(root, (2, 2))
        for _ in range(2):
            with pytest.raises(plugin_runtime.PluginResourceUnsettledError):
                require(client)
        client.activation_ref.scope = ProcessActivationScope(scope.owner_id, str(home), "other", "a" * 64)
        require(client)
        changed.update(status="unknown", stop_requested=False, finished_at=None)
        _other_writer(path, json.dumps(changed).encode())
        client.activation_ref.scope = scope
        with pytest.raises(plugin_runtime.PluginResourceUnsettledError):
            require(client)
    _bounded("activation read/stat", counts)
    # 旧清理证据损坏不能变成已退出，也不影响另一激活。
    changed.update(status="not_started", finished_at=4., stop_requested=True, termination="broken")
    _other_writer(path, json.dumps(changed).encode())
    client.activation_ref.scope = ProcessActivationScope(scope.owner_id, str(home), "other", "a" * 64)
    require(client)
    client.activation_ref.scope = scope
    with pytest.raises(ValueError, match="清理"):
        require(client)


# 函数用途: 采用未运行 ANALYZE 的正式运行库表和索引。
@contextmanager
def _runtime_db(path):
    from contextlib import closing

    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository

    repository = RuntimeRepository(path)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.row_factory = sqlite3.Row
        assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='sqlite_stat1'").fetchone()
        yield repository, conn


# 函数用途: 轮次去重只读命中的最早一行，旧版补账不重复计数，不穿透其他根或会话。
def test_token_lookup(tmp_path):
    from agent_py_agent.agent.memory_archive.tokens import (
        _first_runtime_token_total,
        _missing_runtime_token_turns,
    )

    counts = []
    for n in (5_000, 50_000):
        with _runtime_db(tmp_path / f"{n}.db") as (_, conn):
            conn.executemany("INSERT INTO tok_turns VALUES('root','session',?,?,?,'{')",
                             ((i, str(i), str(i)) for i in range(n)))
            conn.executemany("INSERT INTO tok_turns VALUES(?,?,?,?,?,'{}')", [
                ("root", "session", n, "last", "101"), ("root", "session", n + 1, "last", "202"),
                ("other", "session", n, "new", "1"), ("root", "other", n, "new", "1"),
            ])
            turns = [{"turn_id": tid} for tid in ("last", "new", "new")]
            with _sql_work(conn) as work:
                assert _first_runtime_token_total(conn, "root", "session", "last")[0] == "101"
                assert list(_missing_runtime_token_turns(conn, "root", "session", {"turns": turns})) == turns[1:2]
            counts.append(work[0])
    _bounded("token turns", counts, 5)


# 函数用途: 造完整任务、运行与执行轮，分散到不同线程，加入一条旧坏元数据。
def _finished_runs(conn, n):
    conn.execute(
        "WITH RECURSIVE ids(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM ids WHERE i<?) "
        "INSERT INTO tasks(task_id,owner_id,thread_id,created_at,updated_at) "
        "SELECT 'task-'||i,'local/main','thread-'||i,i,i FROM ids", (n,),
    )
    conn.execute("INSERT INTO task_runs(task_run_id,task_id,status,created_at,updated_at,closed_at) "
                 "SELECT 'tr-'||rowid,task_id,'done',created_at,updated_at,updated_at FROM tasks")
    conn.execute("INSERT INTO agent_runs(agent_run_id,task_run_id,run_id,role,status,current_attempt_id,created_at,updated_at) "
                 "SELECT 'ar-'||rowid,task_run_id,'run-'||rowid,'main','done','at-'||rowid,created_at,updated_at "
                 "FROM task_runs")
    conn.execute("INSERT INTO agent_attempts(attempt_id,agent_run_id,attempt_generation,status,started_at,ended_at) "
                 "SELECT current_attempt_id,agent_run_id,1,status,created_at,updated_at FROM agent_runs")
    conn.execute("UPDATE agent_attempts SET metadata_json='{' WHERE attempt_id='at-1'")


# 函数用途: 只看本线程未关运行的当前未知子轮，列表和写前复核采用同一范围。
def test_unknown_child(tmp_path):
    from contextlib import nullcontext

    from agent_py_agent.agent.runtime_db import child_recovery

    counts = []
    for n in (5_000, 50_000):
        with _runtime_db(tmp_path / f"{n}.db") as (_, conn):
            _finished_runs(conn, n)
            # 旧库里执行轮和任务都已完成，关账时间仍可能为默认零。
            conn.execute("UPDATE task_runs SET closed_at=0 WHERE task_run_id!='tr-5'")
            conn.execute("UPDATE agent_runs SET role='child',parent_agent_run_id='ar-1' "
                         "WHERE agent_run_id IN ('ar-2','ar-3','ar-5')")
            conn.execute("UPDATE agent_attempts SET status='unknown' WHERE started_at BETWEEN 2 AND 5")
            conn.execute("INSERT INTO agent_attempts VALUES('stale','ar-2',0,'unknown',1,0,'{}')")
            conn.execute("UPDATE tasks SET thread_id='thread-2' WHERE task_id IN ('task-4','task-5')")
            view = SimpleNamespace(_runtime_connection=lambda: nullcontext(conn))
            with _sql_work(conn) as work:
                found = child_recovery.unknown_child_attempts_for_thread(view, "thread-2")
                assert [row.attempt_id for row in found] == ["at-2"]
                assert conn.execute(
                    "SELECT 1 " + child_recovery._THREAD_CHILD_UNKNOWN_SCOPE
                    + " AND ar.agent_run_id=? AND ar.current_attempt_id=?",
                    ("thread-2", "unknown", "ar-2", "at-2"),
                ).fetchone()
            counts.append(work[0])
    _bounded("unresolved child", counts, 10)


# 函数用途: 已交接的恢复事件留在各自任务内，查询一个任务或准确执行轮时不遍历它们。
def test_foreground_recovery(tmp_path):
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository

    counts = []
    pending = []
    for n in (5_000, 50_000):
        path = tmp_path / f"{n}.db"
        with _runtime_db(path) as (_, conn):
            conn.execute("DROP INDEX IF EXISTS idx_tasks_thread_task")
            _finished_runs(conn, n)
            conn.execute(
                """INSERT INTO runtime_events(event_id,event_type,attempt_id,agent_run_id,task_run_id,payload_json,created_at)
                   SELECT 'e-'||rowid,'attempt_recovered',current_attempt_id,agent_run_id,task_run_id,
                          '{"operator":"foreground-user-turn"}', created_at FROM agent_runs"""
            )
            conn.execute(
                """INSERT INTO runtime_events(event_id,event_type,attempt_id,agent_run_id,task_run_id,payload_json,created_at)
                   SELECT 'd-'||rowid,'foreground_recovery_notice_delivered',current_attempt_id,agent_run_id,
                          task_run_id,'{}',created_at FROM agent_runs WHERE rowid!=3"""
            )
            conn.commit()
            repository = RuntimeRepository(path)
            with _sql_work(conn) as work:
                delivered = repository._recovery_eligibility_conn(conn, "task-2")
                events = repository._foreground_recovery_events_conn(conn, attempt_ids=("at-2",))
                assert delivered["eligible"] and delivered["handoff_ref"] is None
                assert [event["delivered_event_id"] for event in events] == ["d-2"]
            counts.append(work[0])
            with _sql_work(conn) as work:
                block = repository._recovery_eligibility_conn(conn, "task-3")
                assert block["handoff_ref"]["event_ids"] == ["e-3"] and not block["eligible"]
            pending.append(work[0])
            conn.execute("UPDATE tasks SET thread_id='thread-3' WHERE task_id='task-4'")
            assert repository._recovery_eligibility_conn(conn, "task-3")["eligible"]
    print("pending handoff", pending)
    _bounded("delivered handoff", counts, 10)
    _bounded("pending handoff", pending, 10)


# 函数用途: 查看查询计划。只走主键覆盖索引就不会为正文之后的列追读溢出页。
def test_binding_lookup(tmp_path):
    import json
    import subprocess
    import sys

    from agent_py_agent.agent.conversation.store import ConversationStore
    from agent_py_agent.agent.user_space import kept_files

    probes = []
    for n in (5_000, 50_000):
        root = tmp_path / str(n) / "owners" / "local" / "main"
        root.mkdir(parents=True)
        store = ConversationStore(root / "conversations", initialize=False)
        path = store.storage.bindings_path
        body = json.dumps({f"key-{i}": f"thread-{i}" for i in range(n)}).encode()

        # 函数用途: 按真实会话入口查询同一绑定，第二次应直接命中。
        def lookup():
            return store.threads._read_index_entry_report(path, "key-1", context="conversation.bindings.read")

        try:
            with kept_files.writable_process_scope():
                kept_files.write(path, body, mtime_ns=17)
                assert lookup() == ("thread-1", None)
                with kept_files.transaction(root, scope="user") as conn:
                    statements = []
                    conn.set_trace_callback(statements.append)
                    try:
                        assert lookup() == ("thread-1", None)
                    finally:
                        conn.set_trace_callback(None)
                    plan = [row[3] for sql in statements if "kept_files" in sql
                            for row in conn.execute("EXPLAIN QUERY PLAN " + sql)]
                    print("binding plan", n, plan)
                    assert plan
                    probes.append(sum("kept_files" in op and "COVERING" not in op for op in plan))
                subprocess.run([sys.executable, "-B", "-c", """
import sys
from pathlib import Path
from agent_py_agent.agent.user_space import kept_files
with kept_files.writable_process_scope():
    kept_files.write(Path(sys.argv[1]), sys.stdin.buffer.read(), mtime_ns=17)
""", str(path)], input=body.replace(b'"thread-1"', b'"thread-2"'), check=True)
                assert lookup() == ("thread-2", None)
                kept_files.remove(path)
                assert lookup() == ("", None)
        finally:
            kept_files.close_connections(root)
    _bounded("binding table probes", probes)
    assert probes == [0, 0]


# 函数用途: 同一步两个独立读取者查同一记忆，只运行一次全文排序；身份、范围、到期和查询变了都须重查。
def test_memory_search(tmp_path, monkeypatch):
    from agent_py_agent.agent.common import step_looks
    from agent_py_agent.agent.memory_store import read_index
    from agent_py_agent.agent.memory_store.jsonl import JsonlMemory, MemoryRecord

    searches, initial, work, different = [], [], [], []
    connect = read_index.MemoryReadIndex._connect
    seen = []
    sql_steps = [0]

    # 函数用途: 统计查询消耗的 SQLite 指令。
    def tick():
        sql_steps[0] += 1
        return 0

    # 函数用途: 在实际的索引读连接上记录全文检索次数。
    def traced(index, *, write=False):
        conn = connect(index, write=write)
        if not write:
            conn.set_trace_callback(lambda sql: seen.append(sql) if "entries_fts MATCH" in sql else None)
            conn.set_progress_handler(tick, 1)
        return conn

    monkeypatch.setattr(read_index.MemoryReadIndex, "_connect", traced)
    clock = SimpleNamespace(time=lambda: 2_000_000_000.)
    monkeypatch.setattr(read_index, "time", clock)
    scopes = frozenset({("project", "project:current")})
    for n in (200, 2_000):
        path = tmp_path / str(n) / "memory.jsonl"
        path.parent.mkdir()
        memory = JsonlMemory(path)
        with path.open("w", encoding="utf-8") as stream:
            for i in range(n + 1):
                project = "project:current" if i == n else "project:other"
                if i in (1, n // 2, n - 1):
                    project = "project:rare"
                fact = MemoryRecord(
                    "user", "orchard pear" if i < n else "orchard orange", kind="fact", entry_id=f"fact-{i}",
                    attributes={"scope_type": "project", "scope_key": project},
                    expires_at=2_000_000_001. if i == n else 0.,
                )
                stream.write(fact.to_json() + "\n")
        memory.migrate_tiers()
        for _ in range(n // 1000 + 1):
            coverage = memory.rebuild_read_index()
        assert coverage["status"] == "complete"
        seen.clear()
        clock.time = lambda: 2_000_000_000.
        with step_looks.one_step():
            sql_steps[0] = 0
            rows, first = read_index.MemoryReadIndex(path).query("orchard", scopes=scopes)
            initial.append(sql_steps[0])
            assert [item["id"] for item in rows] == [f"fact-{n}"]
            rows[0]["id"] = "changed"
            sql_steps[0] = 0
            second, actual = read_index.MemoryReadIndex(path).query("orchard", scopes=scopes)
            assert actual == first and [item["id"] for item in second] == [f"fact-{n}"]
            searches.append(len(seen))
            work.append(sql_steps[0])
            index = read_index.MemoryReadIndex(path)
            sql_steps[0] = 0
            assert index.query("pear", scopes=scopes)[0] == []
            different.append(sql_steps[0])
            assert index.query("pear", limit=5)[1]["result_truncated"]
            assert len(index.query("pear", limit=7)[0]) == 7
            rare = frozenset({("project", "project:rare")})
            prefix, report = index.query("orchard", limit=2, scopes=rare)
            full, complete = index.query("orchard", limit=3, scopes=rare)
            assert report["result_truncated"] and not complete["result_truncated"]
            assert len(full) == 3 and full[:2] == prefix
            assert {item["id"] for item in full} == {"fact-1", f"fact-{n // 2}", f"fact-{n - 1}"}
            assert index.query("pear", limit=1, scopes=scopes)[0] == []
            before_semantic = len(seen)
            assert len(index.query("pear", limit=1, scopes=scopes, include_semantic=True)[0]) == 1
            after_semantic = len(seen)
            clock.time = lambda: 2_000_000_001.
            assert not index.query("pear", limit=1, scopes=scopes, include_semantic=True)[0]
        with step_looks.one_step():
            assert not index.query("orchard", scopes=scopes)[0]
    print("memory FTS", searches, "initial", initial, "repeat", work, "different", different)
    assert before_semantic == after_semantic
    assert initial[1] <= initial[0] + 25 and different[1] <= different[0] + 25
    assert work[1] <= work[0] + 25
    assert searches == [1, 1]


# 函数用途: 保持在役集合不变，历史版本放大十倍，核对每份在役正文和当前版本只取一次指纹。
def test_skill_signatures(tmp_path, monkeypatch):
    import os
    from collections import Counter
    from pathlib import Path

    from agent_py_agent.agent.capability import skill_service
    from agent_py_agent.agent.capability.skill_learning_store import (
        LearnedSkill,
        SkillLearningRegistry,
        SkillLearningStore,
    )
    from agent_py_agent.agent.capability.skill_snapshot import skill_content_sha256

    lstat = Path.lstat
    seen = Counter()

    # 函数用途: 记录两种签名函数对同一路径的实际读取。
    def counted(path):
        seen[path] += 1
        return lstat(path)

    counts = []
    for n in (200, 2_000):
        owner = tmp_path / str(n)
        home = SimpleNamespace(owner_home_dir=owner, owner_skill_learning_dir=owner / "learning",
                               shared_skills_dir=owner / "shared", shared_builtin_dir=owner / "builtin")
        policy = SimpleNamespace(owner_id="local/main", skills_enabled=True, enabled_skill_sources=("owner",),
                                 disabled_skills=(), enabled_shared_skills=())
        store = SkillLearningStore.for_home(home)
        skills = {}
        active = set()
        versions = set()
        for i in range(119):
            name = f"manual-{i}"
            text = f"---\nname: {name}\ndescription: 核对旧记录\n---\n逐条核对。\n"
            version = n + 1 if i == 0 else 1
            record = LearnedSkill(name, version, skill_content_sha256(text), "2025", "2026", revision=version)
            skills[name] = record
            path = store.skill_path(name, record=record)
            current = store.versions_dir / name / f"v{version}.md"
            for target in (path, current):
                target.parent.mkdir(parents=True)
                target.write_text(text)
                os.utime(target, (1, 1))
                os.utime(target.parent, (1, 1))
            active.add(path)
            versions.add(current)
        for i in range(n):
            (store.versions_dir / "manual-0" / f"v{i + 1}.md").write_text(f"旧版本 {i}")
        with store.state_lock():
            store.save_registry(SkillLearningRegistry(skills=skills))
        os.utime(store.learned_root, (1, 1))
        os.utime(store.skills_root, (1, 1))
        service = skill_service.SkillsService(home_paths=home, workspace_root=owner, policy_provider=lambda: policy)
        warm = service.snapshot_for(primary_workspace_root=owner)
        assert len(warm.entries) == 119
        seen.clear()
        with monkeypatch.context() as watch:
            watch.setattr(Path, "lstat", counted)
            assert service.snapshot_for(primary_workspace_root=owner) is warm
        counts.append((sum(seen[p] for p in active), sum(seen[p] for p in versions), seen[store.registry_path]))
        changed = store.learned_root / "manual-0" / "SKILL.md"
        _other_writer(changed, changed.read_bytes().replace("旧记录".encode(), "新记录".encode()))
        assert service.snapshot_for(primary_workspace_root=owner).resolve("manual-0").description == "核对新记录"
    print("skill lstat", counts)
    assert counts == [(119, 119, 1)] * 2


# 函数用途: 同一步反复创建策略时只解析每个不同的危险根，换成链接和切换用户仍立即可见。
def test_policy_roots(tmp_path, monkeypatch):
    import os
    import time
    from collections import Counter
    from pathlib import Path

    from agent_py_agent.agent import path_access_policy as policy
    from agent_py_agent.agent.common import cache_freshness, step_looks

    root_calls = []
    file_calls = []
    lstat = os.lstat
    resolve = policy._resolve_root_path
    clock = time.time() + cache_freshness.CACHE_TRUST_AGE_SECONDS * 2
    monkeypatch.setattr(cache_freshness, "time", SimpleNamespace(time=lambda: clock))
    for n in (200, 2_000):
        base = tmp_path / str(n)
        home = base / "home"
        other = base / "other"
        user = base / "user"
        user.mkdir(parents=True)
        other.mkdir()
        monkeypatch.setenv("HOME", str(user))
        owner = home / "owners" / "local" / "main"
        peer = home / "owners" / "providers" / "feishu" / "users" / "example"
        owner.mkdir(parents=True)
        peer.mkdir(parents=True)
        roots = tuple(user / f"root-{i}" for i in range(10))
        for root in roots:
            root.mkdir()
        declarations = [roots[i % len(roots)] for i in range(n)]
        calls = Counter()
        observed = Counter()

        # 函数用途: 区分命中进程内字典与真正到文件系统查询的次数。
        def counted_lstat(path, *, dir_fd=None):
            observed[Path(path)] += 1
            return lstat(path, dir_fd=dir_fd)

        # 函数用途: 统计进入根路径解析的次数，含重复声明和不同策略对象。
        def counted(path, memo=None):
            calls[path] += 1
            return resolve(path, memo)

        # 函数用途: 两种 owner 共用同一批危险根，各自保留自己的权限。
        def build(scope):
            return policy.PathAccessPolicy.from_values(dangerous_roots=declarations, owner_scope_root=scope,
                                                       agent_home_root=home)

        with step_looks.one_step(), monkeypatch.context() as watch:
            watch.setattr(policy, "_resolve_root_path", counted)
            watch.setattr(os, "lstat", counted_lstat)
            for scope in (owner, peer, owner, peer):
                current = build(scope)
                assert current.dangerous_roots == roots
                assert current.owner_scope_root == scope
            root_calls.append(sum(calls[root] for root in roots))
            file_calls.append(sum(observed[root] for root in roots))
            roots[0].rename(user / "retired")
            roots[0].symlink_to(other, target_is_directory=True)
            switched = build(peer)
            assert switched.dangerous_roots[0] == other
            assert switched.check(owner / "private").code == "PATH_CROSS_OWNER_BLOCKED"
            assert current.dangerous_roots[0] == roots[0]
    _bounded("policy lstat", file_calls)
    _bounded("policy root resolutions", root_calls)
    assert max(file_calls) <= 10
    assert max(root_calls) <= 10


# 函数用途: 模拟两个用户分别接管日期目录和工作区，重启不再遍历已查清的目录，旧版新写的仍要接回。
def test_legacy_folders(tmp_path, monkeypatch):
    import json
    import os
    import signal
    import subprocess
    import sys
    import time
    from pathlib import Path

    import pytest

    from agent_py_agent.agent.common import cache_freshness
    from agent_py_agent.agent.user_space import kept_files
    from agent_py_agent.agent.user_space.kept_file_families import FAMILIES, KeptFileFamily
    from agent_py_agent.tests._old_release_trees import child, release_1208

    clock = time.time() + cache_freshness.CACHE_TRUST_AGE_SECONDS * 100
    monkeypatch.setattr(cache_freshness, "time", SimpleNamespace(time=lambda: clock))
    listings, entries, stamps, revisited = [], [], [], []
    family = FAMILIES["user_context_bundle"]
    bindings = FAMILIES["user_ws_conv_channel_bindings"]
    scandir, lstat, match = os.scandir, os.lstat, KeptFileFamily.matches_name
    for n in (200, 2_000):
        looked, listed, names = [], [], []
        home = tmp_path / str(n) / "owners"
        local = home / "local" / "main"
        remote = home / "providers" / "feishu" / "users" / "example"
        days = local.joinpath(*family.relative_dir[:-1])
        workspaces = remote.joinpath(*bindings.relative_dir[:3])
        dates = [days / f"2026-12-{i + 1:02}" for i in range(20)]
        folders = [workspaces / f"w{i}" / "conversations" for i in range(200)]
        for path in dates + folders:
            path.mkdir(parents=True)
        for i in range(n):
            (dates[i % len(dates)] / f"retired-{i}.json.tmp").touch()
            (folders[i % len(folders)] / f"retired-{i}.json").touch()

        # 函数用途: 只数两个待查目录树里的系统调用。
        def listing(path):
            if not isinstance(path, int) and (Path(path).is_relative_to(days) or Path(path).is_relative_to(workspaces)):
                listed.append(Path(path))
            return scandir(path)

        # 函数用途: 另记逐目录核对开销。
        def stamp(path, *, dir_fd=None):
            if Path(path).is_relative_to(days) or Path(path).is_relative_to(workspaces):
                looked.append(path)
            return lstat(path, dir_fd=dir_fd)

        # 函数用途: 每检查一个叶目录条目记一次。
        def count_name(group, name):
            if group in (family, bindings):
                names.append(name)
            return match(group, name)

        # 函数用途: 关掉连接和进程内的已查标记，从数据库重新接手两类目录。
        def reopen():
            for owner, group in ((local, family), (remote, bindings)):
                kept_files.close_connections(owner)
                assert kept_files._ensure_family_active(owner, group)

        try:
            with kept_files.writable_process_scope():
                reopen()
                reopen()
                with monkeypatch.context() as watch:
                    watch.setattr(os, "scandir", listing)
                    watch.setattr(os, "lstat", stamp)
                    watch.setattr(KeptFileFamily, "matches_name", count_name)
                    reopen()
                    listings.append(len(listed))
                    entries.append(len(names))
                    stamps.append(len(looked))
                    listed.clear()
                    changed = dates[3] / "again.json"
                    fresh = workspaces / "fresh" / "conversations" / bindings.filename_suffix
                    fresh.parent.mkdir(parents=True)
                    receipt = child(release_1208(), """
from agent_py_agent.agent.common.json_io import write_private_json_file_atomic_no_newline
write_private_json_file_atomic_no_newline(Path(sys.argv[1]), {"after": 1208})
write_private_json_file_atomic_no_newline(Path(sys.argv[2]), {"after": "restart"})
print(json.dumps([Path(p).read_text() for p in sys.argv[1:]]))
""", changed, fresh)
                    assert [json.loads(item) for item in receipt] == [{"after": 1208}, {"after": "restart"}]
                    (days / "linked").symlink_to(fresh.parent, target_is_directory=True)
                    kept_files.close_connections(local)
                    with pytest.raises(RuntimeError, match="rollback"):
                        with kept_files.transaction(local, scope="user"):
                            assert kept_files.read(changed) == receipt[0].encode()
                            raise RuntimeError("rollback")
                    assert changed.exists()
                    if os.name == "posix":
                        kept_files.close_connections(remote)
                        killed = subprocess.run([sys.executable, "-B", "-c", """
import os, signal, sys
from pathlib import Path
from agent_py_agent.agent.user_space import kept_files
with kept_files.writable_process_scope(), kept_files.transaction(Path(sys.argv[1]), scope="user"):
    assert kept_files.read(Path(sys.argv[2])) == sys.argv[3].encode()
    os.kill(os.getpid(), signal.SIGKILL)
""", str(remote), str(fresh), receipt[1]], check=False)
                        assert killed.returncode == -signal.SIGKILL and fresh.exists()
                    reopen()
                    assert kept_files.read(changed) == receipt[0].encode()
                    assert kept_files.read(fresh) == receipt[1].encode()
                    assert not changed.exists() and not fresh.exists()
                    revisited.append(len(set(listed) & (set(dates + folders) - {changed.parent})))
        finally:
            kept_files.close_connections(local)
            kept_files.close_connections(remote)
    print("legacy entries", entries, "listings", listings, "unrelated", revisited)
    _bounded("legacy lstat", stamps, 2)
    assert entries == listings == revisited == [0, 0]

    # 损坏通配层的记录必须重列，刚被改过的目录连续重启也不能信。
    try:
        with kept_files.writable_process_scope(), monkeypatch.context() as watch:
            with kept_files.transaction(local, scope="user") as conn:
                assert conn.execute(
                    "UPDATE kept_legacy_folders SET children='[' WHERE directory=?",
                    (days.relative_to(local).as_posix(),),
                ).rowcount == 1
            recent = dates[5]
            os.utime(recent, (clock, clock))
            listed.clear()
            watch.setattr(os, "scandir", listing)
            reopen()
            reopen()
            assert listed.count(days) == 1 and listed.count(recent) == 2

            # 第一批写完后打断扫描，重启只补未查清的部分。
            with kept_files.transaction(remote, scope="user") as conn:
                conn.execute("DROP TABLE kept_legacy_folders")
            visited = []

            # 函数用途: 在完成一批目录核对后模拟扫描中断。
            def interrupted(path):
                if not isinstance(path, int) and Path(path).parent.parent == workspaces:
                    visited.append(Path(path))
                    if len(visited) > kept_files._OLDER_PILE_FILES_COUNT:
                        raise OSError("interrupted")
                return scandir(path)

            watch.setattr(os, "scandir", interrupted)
            with pytest.raises(OSError, match="interrupted"):
                reopen()
            watch.setattr(os, "scandir", listing)
            listed.clear()
            reopen()
            assert visited[0] not in listed and visited[-1] in listed
    finally:
        kept_files.close_connections(local)
        kept_files.close_connections(remote)
