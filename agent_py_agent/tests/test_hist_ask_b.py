"""复核旧库接管及变更边界，用执行计数和真实存储结果判定。"""
from __future__ import annotations

from contextlib import closing

from agent_py_agent.agent.memory_store.jsonl import JsonlMemory, MemoryRecord
from agent_py_agent.agent.memory_store.read_index import MemoryReadIndex
from agent_py_agent.agent.user_space.owner_quota import OwnerQuotaEnforcer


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
    print("plan", plans[:1])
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
