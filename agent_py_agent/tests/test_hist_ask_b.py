"""复核旧库接管及变更边界，用执行计数和真实存储结果判定。"""
from __future__ import annotations

import os
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.memory_store.jsonl import JsonlMemory, MemoryRecord
from agent_py_agent.agent.memory_store.read_index import MemoryReadIndex
from agent_py_agent.agent.user_space.owner_quota import OwnerQuotaEnforcer
from agent_py_agent.tests.test_takeover_p1_notice_wire import gateway as gateway


# 函数用途: 给早期项目留下多于一页的记录，此后只向另一项目追加，走正常迁移与索引发布。
def _project_history(root, count):
    root.mkdir(parents=True)
    path = root / "memory.jsonl"
    with path.open("w", encoding="utf-8") as stream:
        for i in range(count):
            scope = "project:earlier" if i < 160 else "project:later"
            content = "故乡 earlier" if i < 160 else "远方 elsewhere"
            record = MemoryRecord("user", f"{content} {i}", kind="fact", entry_id=f"m-{i}",
                                  attributes={"scope_type": "project", "scope_key": scope,
                                              "subject_key": f"k-{count-i}"})
            stream.write(record.to_json() + "\n")
    memory = JsonlMemory(path)
    memory.migrate_tiers()
    for _ in range(count // 1000 + 1):
        if memory.rebuild_read_index()["status"] == "complete":
            break
    index = MemoryReadIndex(path)
    assert index.coverage()["indexed_records"] == count
    return index


# 函数用途: 保留 1208 已有的主题范围索引和全部水位，去掉后来增加的范围倒序索引。
def _old_schema(index):
    with closing(index._connect(write=True)) as conn, conn:
        conn.execute("DROP INDEX IF EXISTS entries_scope_recent")
        assert conn.execute("SELECT 1 FROM sqlite_schema WHERE name='entries_scope_subject'").fetchone()
        assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='sqlite_stat1'").fetchone()


# 函数用途: 读取实际索引定义，不依赖版本号推断已安装。
def _recent_installed(index):
    with closing(index._connect()) as conn:
        return bool(conn.execute("SELECT 1 FROM sqlite_schema WHERE name='entries_scope_recent'").fetchone())


# 函数用途: 普通小增量只发表水位，另一次维护即使没有新记录也能独立补建索引。
def test_legacy_increment_and_maintenance(tmp_path, monkeypatch):
    observations = []
    for n in (1_500, 15_000):
        root = tmp_path / str(n)
        index = _project_history(root, n)
        _old_schema(index)
        # 模拟旧库未建过倒序索引、没有回收空页的状态，压实仅限本次合成夹具。
        with closing(index._connect(write=True)) as conn:
            conn.execute("VACUUM")
            assert conn.execute("PRAGMA freelist_count").fetchone()[0] == 0
        quota = OwnerQuotaEnforcer(root, max_bytes=1024 ** 3)
        memory = JsonlMemory(index.store.path, quota_enforcer=quota)
        admissions = []
        original = MemoryReadIndex._admit_sqlite

        # 函数用途: 保留真实配额检查，同时记录为两类工作分别申请的页空间。
        def observe(self, admission, growth):
            admissions.append(growth)
            return original(self, admission, growth)

        with monkeypatch.context() as patch:
            patch.setattr(MemoryReadIndex, "_admit_sqlite", observe)
            added, = memory.apply_batch([{"action": "replace", "entry_id": "m-17", "expected_version": 1,
                                          "content": "new detail"}])
            increment = (index.coverage()["indexed_records"], _recent_installed(index), tuple(admissions))
            admissions.clear()
            # 另一写者若先追平本次水位，迟到的提交回调也不是定期维护。
            memory._after_commit_indexes([added])
            assert not admissions and not _recent_installed(index)
            rebuilt = JsonlMemory(index.store.path, quota_enforcer=quota)
            progress = rebuilt.rebuild_read_index()
            installed = _recent_installed(index)
            reserved = tuple(admissions)
            admissions.clear()
            rebuilt.rebuild_read_index()
            assert not admissions
        assert rebuilt.read_ids([added.entry_id])[0].content == "new detail"
        assert progress["status"] == "complete"
        observations.append((n, increment, installed, reserved))
        print("increment / maintenance", observations[-1])
    for n, (covered, created, batch), installed, reserve in observations:
        assert (covered, created) == (n, False)
        assert installed and len(batch) == len(reserve) == 1 and reserve[0] > batch[0]
    assert abs(observations[0][1][2][0] - observations[1][1][2][0]) < 4096


# 函数用途: 对真实查询按语句起止计数，保留计划以免仅因过滤结果为空误判。
def _measured_window(index, monkeypatch, text, scopes, *, semantic):
    counter = [0]
    switches = []
    connect = index._connect

    # 函数用途: 只观测本次查询使用的连接。
    def measured():
        conn = connect()
        conn.set_progress_handler(lambda: counter.__setitem__(0, counter[0] + 1), 1)

        # 函数用途: 划分词面与语义查询，不把索引内部附加语句当成另一轮请求。
        def trace(sql):
            if sql.startswith("SELECT") and " FROM entries" in sql:
                switches.append((sql, counter[0]))

        conn.set_trace_callback(trace)
        return conn

    with monkeypatch.context() as patch:
        patch.setattr(index, "_connect", measured)
        rows, coverage = index.query(text, scopes=scopes, include_semantic=semantic, limit=32)
    plans = []
    with closing(connect()) as conn:
        for sql, start in switches:
            if ("ORDER BY e.rowid DESC" if semantic else "entries_fts MATCH") in sql:
                plans.append([r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql)])
    if semantic:
        assert len(plans) == 1 and "SEARCH e USING INDEX entries_scope_subject" in plans[0][0]
    print("plan", plans[-1:])
    return rows, coverage, counter[0] - (switches[-1][1] if semantic else 0)


# 函数用途: 没有任何增量的完整旧库，在维护前不得为了找早期项目而倒扫所有别的项目。
def test_untouched_legacy_scope(tmp_path, monkeypatch):
    costs = []
    upgrades = []
    for n in (5_000, 50_000):
        index = _project_history(tmp_path / str(n), n)
        _old_schema(index)
        rows, report, cost = _measured_window(index, monkeypatch, "unmatched", [("project", "project:earlier")],
                                              semantic=True)
        assert report["semantic_window_truncated"]
        assert [row["id"] for row in rows] == [f"m-{i}" for i in range(159, 127, -1)]
        assert not _recent_installed(index)
        costs.append(cost)
        JsonlMemory(index.store.path).rebuild_read_index()
        upgrades.append(_recent_installed(index))
    print("legacy scoped VM / installed", costs, upgrades)
    # 仍须核验代次清单中的分片键。十倍库多 45 个键，禁止为额外 45,000 行付费。
    assert costs[1] <= costs[0] + 300
    assert all(upgrades)


# 函数用途: 构造本人活动树和版本树，走正常的技能发现及目录代次登记。
def _catalog(root, n, provider):
    from types import SimpleNamespace

    from agent_py_agent.agent.capability.skill_service import SkillsService
    from agent_py_agent.agent.user_space import kept_files
    from agent_py_agent.tests.test_hist_ask import _learned
    from agent_py_agent.tests.test_hist_usage import _home

    home = _home(root, provider)
    owner = home.owner_home_dir
    store = _learned(home, n)
    policy = SimpleNamespace(owner_id="local/main" if provider == "local" else "feishu/ou_hist",
                             skills_enabled=True, enabled_skill_sources=("owner",),
                             disabled_skills=(), enabled_shared_skills=())
    kept_files._user_repo(owner, writable=True)
    service = SkillsService(home_paths=home, workspace_root=owner, policy_provider=lambda: policy)
    return home, store, service


# 函数用途: 在借出签名后、读目录代次前由另一个进程原位再改一次，前后均与登记内容不同。
@pytest.mark.parametrize("provider", ["local", "feishu"])
def test_changed_between_projection_and_catalog(tmp_path, monkeypatch, provider):
    import subprocess
    import sys

    from agent_py_agent.agent.capability import skill_learning_versions as versions
    from agent_py_agent.agent.common import step_looks
    from agent_py_agent.agent.user_space import kept_files

    observed = []
    project = versions.learning_catalog_projection
    for n in (200, 2_000):
        with kept_files.writable_process_scope():
            home, store, service = _catalog(tmp_path / str(n), n, provider)
            owner = home.owner_home_dir
            name = f"manual-{n - 1}"
            path = store.learned_root / name / "SKILL.md"
            body = path.read_text()
            path.write_text(body.replace("旧记录", "改一次"))
            first = service.snapshot_for(primary_workspace_root=owner)
            assert first.resolve(name).description == "改一次"
            assert service.snapshot_for(primary_workspace_root=owner) is first
            writes = []

            # 函数用途: 确保外部进程在两次真实读取之间写完，避免用时间猜竞态。
            def edit_after_read(paths, *, recommended_limit, explore_percent):
                value = project(paths, recommended_limit=recommended_limit, explore_percent=explore_percent)
                subprocess.run([sys.executable, "-I", "-c",
                                "import sys,pathlib;pathlib.Path(sys.argv[1]).write_bytes(sys.stdin.buffer.read())",
                                str(path)], input=body.replace("旧记录", "改两次").encode(), check=True)
                writes.append(path)
                return value

            with step_looks.one_step(), monkeypatch.context() as patch:
                patch.setattr(versions, "learning_catalog_projection", edit_after_read)
                service.snapshot_for(primary_workspace_root=owner)
            assert writes == [path]
            with step_looks.one_step():
                new = service.snapshot_for(primary_workspace_root=owner)
            visits = []
            original = Path.lstat

            # 函数用途: 验证变更被发现之后，稳定请求仍然不必逐文件重读。
            def counted(file):
                visits.append(file)
                return original(file)

            with step_looks.one_step(), monkeypatch.context() as patch:
                patch.setattr(Path, "lstat", counted)
                assert service.snapshot_for(primary_workspace_root=owner) is new
            observed.append((new.resolve(name).description, len(visits)))
            kept_files.close_connections(owner)
    print("in-place edit / lstat", provider, observed)
    assert [result for result, _ in observed] == ["改两次", "改两次"]
    if hasattr(os, "O_NOFOLLOW_ANY"):
        assert max(count for _, count in observed) <= 20


# 函数用途: 真实归档移走在役目录，稳定期不得重建全册。恢复和损坏仍能单独发现。
@pytest.mark.parametrize("provider", ["local", "feishu"])
def test_archived_learning_state(tmp_path, monkeypatch, provider):
    from agent_py_agent.agent.capability import skill_learning_versions as versions
    from agent_py_agent.agent.common import step_looks
    from agent_py_agent.agent.user_space import kept_files
    from agent_py_agent.tests.test_hist_ask import _old

    costs = []
    original = versions._stat_signature
    for n in (200, 2_000):
        with kept_files.writable_process_scope():
            home, store, service = _catalog(tmp_path / str(n), n, provider)
            owner = home.owner_home_dir
            name = "manual-0"
            with store.state_lock():
                store._transition_archive_locked(store.load_registry(), name)
            _old(store.registry_path)
            _old(store.learned_root)
            assert store.archived_skill_path(name).is_file()
            assert not store.skill_path(name).exists()
            warm = service.snapshot_for(primary_workspace_root=owner)
            assert len(warm.entries) == n - 1
            visits = []

            # 函数用途: 统计实际在役文件、历史版本和注册表的核验次数。
            def counted(path):
                visits.append(path)
                return original(path)

            with step_looks.one_step(), monkeypatch.context() as patch:
                patch.setattr(versions, "_stat_signature", counted)
                assert service.snapshot_for(primary_workspace_root=owner) is warm
            costs.append(len(visits))
            with store.state_lock():
                store._transition_restore_locked(store.load_registry(), name)
            _old(store.registry_path)
            _old(store.learned_root)
            with step_looks.one_step():
                restored = service.snapshot_for(primary_workspace_root=owner)
                assert restored.resolve(name).frozen_path
            damaged = store.versions_dir / name / "v2.md"
            damaged.write_bytes(b"\xff")
            with step_looks.one_step():
                current = service.snapshot_for(primary_workspace_root=owner)
                assert not current.resolve(name).frozen_path
                assert current.resolve("manual-1").frozen_path
            kept_files.close_connections(owner)
    print("archived skill stats", provider, costs)
    if hasattr(os, "O_NOFOLLOW_ANY"):
        assert max(costs) <= 5


# 函数用途: 同词只命中外部、命中本项目多页及本项目自身放大时，分别比较访问量、排序和截断。
def test_scoped_lexical_hits(tmp_path, monkeypatch):
    import json

    from agent_py_agent.tests.test_hist_ask import _original_window

    samples = []
    for n in (5_000, 50_000):
        index = _project_history(tmp_path / str(n), n)
        paths = json.dumps([seg.get("index_key", seg["path"]) for seg in index.store.manifest()["segments"]])
        earlier = [("project", "project:earlier")]
        later = [("project", "project:later")]
        work = []
        for text, scopes in (("elsewhere", earlier), ("earlier elsewhere", earlier),
                             ("elsewhere", later), ("earlier elsewhere", earlier + later)):
            with closing(index._connect()) as conn:
                expected, truncated, _ = _original_window(conn, paths, text, scopes, 32, False)
            rows, coverage, cost = _measured_window(index, monkeypatch, text, scopes, semantic=False)
            assert ([row["id"] for row in rows], coverage["result_truncated"]) == (expected, truncated)
            if text == "elsewhere" and scopes == earlier:
                assert not rows
            else:
                assert len(rows) == 32 and truncated
            work.append(cost)
        print("project word VM", n, work)
        samples.append(work)
    assert samples[1][0] <= samples[0][0] + 1000
    assert samples[1][1] <= samples[0][1] + 1000


# 函数用途: 同一线程既有大量已结束运行也有已送达恢复，只允许读取仍待交接的主轮和本线程子轮。
@pytest.mark.parametrize("owner", ["local/main", "feishu/person"])
def test_pending_in_one_long_thread(tmp_path, owner):
    import sqlite3
    import subprocess
    import sys
    from contextlib import nullcontext
    from types import SimpleNamespace

    from agent_py_agent.agent.agent_core.runtime_mixin import _pending_foreground_recovery_attempts
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
    from agent_py_agent.tests.test_hist_question import _finished_runs, _runtime_db, _sql_work

    current = {"agent_run_id": "ar-2"}
    params = SimpleNamespace(task_attributes={"conversation_thread_id": "same"})
    counts = []
    for n in (5_000, 50_000):
        path = tmp_path / owner / f"{n}.db"
        with _runtime_db(path) as (_, conn):
            _finished_runs(conn, n)
            conn.execute("UPDATE tasks SET thread_id=CASE WHEN task_id='task-4' THEN 'other' ELSE 'same' END,owner_id=?",
                         (owner,))
            conn.execute("UPDATE agent_runs SET parent_agent_run_id='ar-2' WHERE agent_run_id!='ar-2'")
            conn.execute(
                """INSERT INTO runtime_events(event_id,event_type,attempt_id,agent_run_id,payload_json,created_at)
                   SELECT 'e-'||rowid,'attempt_recovered',current_attempt_id,agent_run_id,
                          CASE WHEN rowid=1 THEN '{' ELSE json_object('operator','foreground-user-turn',
                          'recovery_target','child_agent_run','thread_id',CASE WHEN rowid=5 THEN 'other' ELSE 'same' END)
                          END,created_at FROM agent_runs ORDER BY -rowid"""
            )
            conn.execute(
                """INSERT INTO runtime_events(event_id,event_type,attempt_id,agent_run_id,created_at)
                   SELECT 'd-'||rowid,'foreground_recovery_notice_delivered',current_attempt_id,agent_run_id,created_at
                   FROM agent_runs WHERE rowid>5"""
            )
            conn.commit()
            view = SimpleNamespace(_runtime_connection=lambda: nullcontext(conn))
            with _sql_work(conn) as work:
                assert _pending_foreground_recovery_attempts(view, current, params) == ("at-3", "at-2")
            counts.append(work[0])
            # 接管未安装投影的旧库，必须从已提交事件恢复，直到另一进程真正确认才消失。
            conn.execute("DROP TABLE IF EXISTS pending_foreground_recoveries")
            if n == 5_000:
                conn.execute("DELETE FROM metadata WHERE key='sqlite_schema_fingerprint'")
        reopened = RuntimeRepository(path)
        assert _pending_foreground_recovery_attempts(reopened, current, params) == ("at-3", "at-2")
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("INSERT INTO runtime_events(event_id,event_type,attempt_id,agent_run_id,created_at) "
                         "VALUES('rolled','foreground_recovery_notice_delivered','at-2','ar-2',1)")
            conn.rollback()
            conn.execute("UPDATE runtime_events SET payload_json='{' WHERE event_id='e-3'")
            conn.commit()
            assert _pending_foreground_recovery_attempts(reopened, current, params) == ("at-2",)
            conn.execute("UPDATE runtime_events SET payload_json=json_object('operator','foreground-user-turn',"
                         "'recovery_target','child_agent_run','thread_id','same') WHERE event_id='e-3'")
            conn.commit()
            assert _pending_foreground_recovery_attempts(reopened, current, params) == ("at-3", "at-2")
        subprocess.run([sys.executable, "-I", "-c", """
import sqlite3,sys
from contextlib import closing
with closing(sqlite3.connect(sys.argv[1])) as db, db:
    db.execute("INSERT INTO runtime_events(event_id,event_type,attempt_id,agent_run_id,created_at) "
               "VALUES('done','foreground_recovery_notice_delivered','at-3','ar-3',2)")
""", str(path)], check=True)
        assert _pending_foreground_recovery_attempts(reopened, current, params) == ("at-2",)
    print("one thread recovery VM", owner, counts)
    assert counts[1] <= counts[0] + 30


# 函数用途: 复现旧账本两个分页索引和十三种筛选组合，由真实 SQLite 维护每个索引。
def _legacy_ledger(conn):
    from itertools import combinations

    columns = ("task_id", "role", "model", "status")
    definitions = {"task_keyset": ("task_id",), "model_keyset": ("model",)}
    for width in range(1, len(columns) + 1):
        for keys in combinations(columns, width):
            if keys not in {("task_id",), ("model",)}:
                definitions["filter_" + "_".join(keys)] = keys
    for suffix, keys in definitions.items():
        conn.execute("CREATE INDEX IF NOT EXISTS idx_llm_records_" + suffix + " ON llm_call_records(owner_id,"
                     + ",".join(keys) + ",created_at DESC,record_id DESC)")
    return {"idx_llm_records_" + key for key in definitions}


# 函数用途: 老账本升级及回退重建后再升级，逐次核对账本总数、用量和热写 SQL。
@pytest.mark.parametrize("owner", ["local/main", "feishu/person"])
def test_retired_ledger_indexes(tmp_path, monkeypatch, owner):
    import sqlite3
    from types import SimpleNamespace

    from agent_py_agent.agent.agent_core.model import llm_metrics
    from agent_py_agent.agent.contracts.model_call_ledger import ModelCallRecord
    from agent_py_agent.agent.io import sqlite_pool
    from agent_py_agent.agent.runtime_db.operation_index_maintenance import (
        install_operation_created_index,
    )
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
    from agent_py_agent.agent.runtime_db.schema import runtime_db_path

    observed = []
    connect = sqlite_pool.open_budgeted_sqlite
    for n in (5_000, 50_000):
        home = tmp_path / str(n) / owner
        path = runtime_db_path(home)
        RuntimeRepository(path)
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute(
                "WITH RECURSIVE ids(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM ids WHERE i<?) "
                "INSERT INTO llm_call_records(record_id,call_id,owner_id,status,started_at,created_at,input_tokens) "
                "SELECT 'old-'||i,'old-'||i,?,'completed',0,i,2 FROM ids", (n, owner))
            conn.execute("DELETE FROM metadata WHERE key='sqlite_schema_fingerprint'")
            previous = _legacy_ledger(conn)
            assert len(previous) == 15
        remaining = []
        for turn in range(2):
            RuntimeRepository(path)
            assert install_operation_created_index(path, budget_ms=60_000) == "installed"  # 旧索引由空闲时的后台来删
            with closing(sqlite3.connect(path)) as conn, conn:
                indexes = {row[1] for row in conn.execute("PRAGMA index_list(llm_call_records)")}
                remaining.append(len(previous & indexes))
                assert "idx_llm_records_owner_created" in indexes
                assert conn.execute("SELECT count(*),sum(input_tokens) FROM llm_call_records").fetchone() == (
                    n + turn, n * 2 + turn * 7)
                if not turn:
                    # 1208 扩展可以单独接管，补旧索引时不会改运行库结构摘要。
                    _legacy_ledger(conn)
                    conn.execute("INSERT INTO llm_call_records(record_id,call_id,owner_id,status,started_at,created_at,"
                                 "input_tokens) VALUES('back','back',?,'completed',0,1,7)", (owner,))
        statements = []

        # 函数用途: 独立记账入口也不能每次都重发建表建索引语句。
        def tracked(path, *, timeout):
            db = connect(path, timeout=timeout)
            db.set_trace_callback(statements.append)
            return db

        agent = SimpleNamespace(config=SimpleNamespace(llm_call_records_enabled=True, llm_call_records_max_rows=n * 2),
                                home_paths=SimpleNamespace(owner_id=owner, owner_home_dir=home))
        sink = llm_metrics.make_record_sink(agent)
        with monkeypatch.context() as patch:
            patch.setattr(sqlite_pool, "open_budgeted_sqlite", tracked)
            for call_id in ("new", "new", "next"):
                sink(ModelCallRecord(call_id=call_id, backend="echo", model="m", status="finished", started_at=10.,
                                     finished_at=11., input_tokens=3, accounted_input_tokens=3))
        with closing(sqlite3.connect(path)) as conn:
            assert conn.execute("SELECT count(*),sum(input_tokens) FROM llm_call_records").fetchone() == (n + 3, n * 2 + 13)
        ddl = sum(stmt.lstrip().startswith(("CREATE", "DROP", "ALTER")) for stmt in statements)
        observed.append((remaining, ddl, statements.count("COMMIT")))
    print("retired after upgrades / DDL / commits", owner, observed)
    assert observed == [([0, 0], 0, 3)] * 2


# 函数用途: 同一用户另一会话改动时仍能复用本页，另一个进程等长同时间改本行时必须作废。
@pytest.mark.parametrize("kind", ["local", "feishu"])
def test_notice_row_isolation(tmp_path, kind):
    import subprocess
    import sys

    from agent_py_agent.agent.conversation.store import ConversationStore
    from agent_py_agent.agent.gateway_parts import http_handlers as handlers
    from agent_py_agent.agent.user_space import kept_files
    from agent_py_agent.agent.user_space.kept_file_families import resolve_kept_path
    from agent_py_agent.tests.test_asset_usage_store import _owners

    costs, invalidations = [], []
    for n in (5_000, 50_000):
        root = _owners(tmp_path / str(n))[kind].owner_home_dir
        store = ConversationStore(root / "conversations", initialize=False)
        selected = store.storage.thread_path("thread-a")
        other = store.storage.thread_path("thread-b")
        ref = resolve_kept_path(selected)
        body = b'{"thread_id":"thread-a","title":"first"}'
        try:
            with kept_files.writable_process_scope():
                kept_files.write(selected, body, mtime_ns=17)
                kept_files.write(other, body.replace(b"thread-a", b"thread-b"), mtime_ns=17)
                with kept_files.transaction(root, scope="user") as conn:
                    conn.execute("""WITH RECURSIVE seq(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM seq WHERE i<?)
                        INSERT INTO kept_files(family,key,body,mtime_ns,revision)
                        SELECT ?, 'history-'||i||'.json', ?, i, i FROM seq""",
                                 (n, ref.family.name, ref.family.stored(body)))
                    conn.execute("UPDATE kept_families SET changes=changes+? WHERE family=?", (n, ref.family.name))
                before = handlers._capture_notice_path_stamps((selected,))
                assert before is not None
                kept_files.write(other, b"{", mtime_ns=17)
                with kept_files.transaction(root, scope="user") as conn:
                    cost = [0]
                    conn.set_progress_handler(lambda: cost.__setitem__(0, cost[0]+1), 1)
                    try:
                        after = handlers._capture_notice_path_stamps((selected,))
                    finally:
                        conn.set_progress_handler(None, 0)
                    assert cost[0] > 0
                    costs.append(cost[0])
                    invalidations.append(int(after != before))
                subprocess.run([sys.executable, "-B", "-c", """
from pathlib import Path
import sys
from agent_py_agent.agent.user_space import kept_files
with kept_files.writable_process_scope():
    kept_files.write(Path(sys.argv[1]), sys.stdin.buffer.read(), mtime_ns=17)
""", str(selected)], input=body.replace(b"first", b"other"), check=True)
                changed = handlers._capture_notice_path_stamps((selected,))
                assert changed is not None and changed != after
                kept_files.remove(selected)
                assert handlers._capture_notice_path_stamps((selected,)) != changed
        finally:
            kept_files.close_connections(root)
    print("notice", kind, "other invalidations", invalidations, "VM", costs)
    assert invalidations == [0, 0]
    assert costs[1] <= costs[0] + 20


# 函数用途: 通过真实长询首读和到期回包，逐次统计另一会话更新造成的完整重读。
def test_notice_other_conversation_over_http(gateway):
    from contextlib import ExitStack
    from unittest.mock import patch

    from agent_py_agent.agent.gateway_parts import http_handlers as handlers
    from agent_py_agent.agent.user_space import kept_files
    from agent_py_agent.agent.user_space.kept_file_families import resolve_kept_path
    from agent_py_agent.tests.kept_helpers import use_every_family
    from agent_py_agent.tests.test_r5_w51_notice_concurrency_and_ui import _idling
    from agent_py_agent.tests.test_takeover_p1_notice_wire import begin, bind, eventually, finish

    server, agent, client = gateway
    selected, other = bind(agent, "this-page"), bind(agent, "other-page")
    root = agent.home_paths.owner_home_dir
    kept_files.enable_gateway_on_startup(server.paths.root)
    use_every_family(root)
    path = agent.conversation_store.storage.thread_path(other)
    ref = resolve_kept_path(path)
    payload = kept_files.read(path)
    counts = []
    for n in (5_000, 50_000):
        with kept_files.transaction(root, scope="user") as conn:
            conn.execute("""WITH RECURSIVE seq(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM seq WHERE i<?)
                INSERT OR IGNORE INTO kept_files(family,key,body,mtime_ns,revision)
                SELECT ?, 'past-'||i||'.json', ?, i, i FROM seq""", (n, ref.family.name, ref.family.stored(payload)))
            conn.execute("UPDATE kept_families SET changes=changes+changes() WHERE family=?", (ref.family.name,))
        seed = client.request_background_notices("this-page", after=0, cursor_thread_id=selected)
        assert seed["ok"] and seed["thread_id"] == selected
        with ExitStack() as stack:
            reader = stack.enter_context(patch.object(handlers, "read_gateway_client_notices",
                                                      wraps=handlers.read_gateway_client_notices))
            sock = begin(server, stack, "this-page", selected, cursor=seed["cursor"],
                         stream=seed["event_stream_id"], wait=0.6)
            eventually(lambda: _idling(server.server._deferred) == 1 and reader.call_count == 1)
            kept_files.write(path, payload + b" ")
            status, page = finish(sock)
            assert status == 200 and page["ok"] and page["thread_id"] == selected
            assert page["cursor"] == seed["cursor"] and not page["notices"]
            counts.append(reader.call_count)
    print("notice HTTP page reads", counts)
    assert counts == [1, 1]
