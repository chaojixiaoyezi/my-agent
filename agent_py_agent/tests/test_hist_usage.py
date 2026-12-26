"""历史量翻十倍，使用账清理和目录复核只处理到期或变化的记录。"""
from __future__ import annotations

import json
import subprocess
import sys
import time

import pytest

from agent_py_agent.agent.assets import usage_store as usage
from agent_py_agent.agent.common.home_paths import home_paths
from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionReport
from agent_py_agent.agent.user_space import owner_maintenance as maintenance
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home, home_paths_with_owner


# 函数用途: 在隔离根分别走本地和飞书的正规用户目录。
def _home(root, provider):
    local = ensure_my_agent_home(root)
    if provider == "local":
        return local
    return home_paths_with_owner(home_paths(root), ensure_owner_home(root, OwnerIdentity("feishu", "user", "ou_hist")))


# 函数用途: 一半已清过明细的同秒轮次，一半新轮次，所有镜像均在保留期内。
def _seed_usage(home, count, now):
    with usage.usage_connection(home.owner_home_dir) as db:
        older = now - 40 * 86400
        db.execute("""
            WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i<?)
            INSERT INTO usage_rounds SELECT printf('srun_%032x',i),'job','','done',0,?,
                CASE WHEN i<=? THEN ? ELSE ? END,1,0,0,0,0,0,0,0,'complete',?,'v1','' FROM n
        """, (count, older - 1, count // 2, older, now, now))
        db.execute("""INSERT INTO run_asset_usage SELECT 'summary:'||run_id,'script','fixed','runner',
                      '','',1,0,'done',ended_at,'' FROM usage_rounds""")
        db.execute("""INSERT INTO usage_skill_events SELECT rowid,ended_at,'skill','executed',run_id,run_id,''
                      FROM usage_rounds""")
        db.execute("""INSERT INTO usage_skill_outcomes SELECT 'skill',run_id,'helped',ended_at FROM usage_rounds""")
        usage._save_state(db, "prune", {"ended_at": older, "run_id": f"srun_{count // 2:032x}"})


# 函数用途: 只数实际清理语句的 SQLite 虚拟机指令，再检查原样执行的语句计划。
def _measure_prune(db, now):
    statements = []
    steps = 0

    # 函数用途: 每条虚拟机指令加一，不中断查询。
    def step():
        nonlocal steps
        steps += 1
        return 0

    db.set_trace_callback(statements.append)
    db.set_progress_handler(step, 1)
    try:
        assert usage.prune_usage(db, now=now) == 0
    finally:
        db.set_progress_handler(None, 0)
        db.set_trace_callback(None)
    plans = [row[3] for sql in statements if sql.startswith(("SELECT", "DELETE"))
             for row in db.execute("EXPLAIN QUERY PLAN " + sql)]
    return steps, plans


# 函数用途: 模拟旧库、续点和别的进程补入过期记录，验证空转开销和保留边界。
@pytest.mark.parametrize("provider", ["local", "feishu"])
def test_prune_seeks_past_finished_rounds(tmp_path, provider):
    counts, roots = [], []
    now = time.time()
    for size in (5000, 50000):
        home = _home(tmp_path / str(size), provider)
        root = home.owner_home_dir
        roots.append(root)
        _seed_usage(home, size, now)
        with usage.usage_connection(root) as db:
            db.executescript("""
                DROP INDEX IF EXISTS usage_rounds_expiry;
                DROP INDEX IF EXISTS run_asset_summary_expiry;
                DROP INDEX IF EXISTS usage_skill_events_expiry;
                DROP INDEX IF EXISTS usage_skill_outcomes_expiry;
            """)
        with usage.usage_connection(root) as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == 1
            assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_stat1'").fetchone()
            steps, plans = _measure_prune(db, now)
            counts.append(steps)
        subprocess.run([sys.executable, "-I", "-c", """
import sqlite3, sys
with sqlite3.connect(sys.argv[1]) as db:
    cut = float(sys.argv[2]) - 92 * 86400
    db.execute("INSERT INTO usage_skill_events VALUES(-1,?,'s','executed','t','t','')", (cut-1,))
    db.execute("INSERT INTO usage_skill_outcomes VALUES('s','t','helped',?)", (cut-1,))
    db.execute("INSERT INTO run_asset_usage VALUES('summary:x','script','a','runner','','',1,0,'done',?,'')", (cut-1,))
    db.execute("INSERT INTO run_asset_usage VALUES('summary:y','script','a','runner','','',1,0,'done',?,'')", (cut,))
    db.execute("UPDATE usage_rounds SET ended_at=? WHERE rowid=1", (cut-1,))
    db.execute("INSERT INTO usage_state VALUES('lookup_retry:srun_00000000000000000000000000000001','{')")
""", str(usage.usage_db_path(root)), str(now)], check=True)
        with usage.usage_connection(root) as db:
            assert usage.prune_usage(db, now=now, limit=1) == 4
            assert not db.execute("SELECT 1 FROM usage_state WHERE key LIKE 'lookup_retry:%'").fetchone()
            assert db.execute("SELECT run_id FROM run_asset_usage WHERE ended_at<=?", (now - 92 * 86400,)).fetchone()[0] == "summary:y"
            assert usage.prune_usage(db, now=now) == 0
    print(provider, "prune VM", counts, plans)
    assert counts[1] <= counts[0] + 20 and max(counts) < 500, (counts, plans)
    assert not any("SCAN " in plan or "TEMP B-TREE" in plan for plan in plans)
    assert sum("expiry" in plan for plan in plans) == 5
    for root in roots:
        with usage.usage_connection(root) as db:
            usage._save_state(db, "prune", {})
            db.execute("""INSERT INTO run_asset_usage SELECT run_id,'fingerprint','v','script',
                          '','',1,0,'done',ended_at,'' FROM usage_rounds WHERE rowid IN (2,3)""")
            assert usage.prune_usage(db, now=now, limit=1) == 1
            assert usage._state(db, "prune", {})["run_id"] == f"srun_{2:032x}"
        with usage.usage_connection(root) as db:
            assert usage.prune_usage(db, now=now, limit=1) == 1
            assert usage._state(db, "prune", {})["run_id"] == f"srun_{3:032x}"


# 函数用途: 同一留存周期持续分片，在下一周期才再次运行使用账，续片保留上次回执。
@pytest.mark.parametrize("provider", ["local", "feishu"])
def test_usage_once_per_daily_pass(tmp_path, provider, monkeypatch):
    now = time.time()
    calls = []
    original = usage.run_owner_usage_maintenance_isolated

    # 函数用途: 统计真实使用账入口的调用。
    def maintain(home, *, now):
        calls.append(now)
        return original(home, now=now)

    # 函数用途: 用连续推进的留存游标稳定触发续片。
    def retain(home, *, now, config, scan_budget):
        return MemoryRetentionReport(True, (), scan_partial=True, scan_cursor={"step": now.timestamp()})

    monkeypatch.setattr(usage, "run_owner_usage_maintenance_isolated", maintain)
    monkeypatch.setattr(maintenance, "apply_owner_retention", retain)
    counts = []
    for size in (200, 2000):
        home = _home(tmp_path / str(size), provider)
        _seed_usage(home, size, now)
        calls.clear()
        for offset in (0, 1, 2, 86401):
            assert maintenance.run_owner_retention_if_due(home, now=now + offset, include_global_indexes=False).ran
            receipt = json.loads((home.owner_data_dir / "maintenance.json").read_text(encoding="utf-8"))
            assert receipt["asset_usage"]["executed"]
        counts.append(len(calls))
    print(provider, "usage passes", counts)
    assert counts == [2, 2] and calls == [now, now + 86401]
