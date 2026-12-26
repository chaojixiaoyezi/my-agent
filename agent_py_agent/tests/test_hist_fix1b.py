"""第二段回归。用相同待办核验两种用户和十倍历史的工作量。"""
from __future__ import annotations

import subprocess
import sys
import time

import pytest

from agent_py_agent.agent.assets import usage_store as usage
from agent_py_agent.tests import test_hist_usage as history
from agent_py_agent.tests.test_hist_memory import _file_calls


# 函数用途: 在其他进程写入异常结束时间，验证翻页、保留错误原因和正常过期清理。
@pytest.mark.parametrize("provider", ["local", "feishu"])
def test_invalid_expiry(tmp_path, provider):
    now = time.time()
    costs, states = [], []
    for count in (5000, 50000):
        home = history._home(tmp_path / str(count), provider)
        root = home.owner_home_dir
        history._seed_usage(home, count, now)
        damaged = [history._pending(root, i, now, "pwd")["run_id"] for i in range(50001, 50004)]
        subprocess.run([sys.executable, "-I", "-c", """
import sqlite3, sys
with sqlite3.connect(sys.argv[1]) as db:
    db.executemany('UPDATE usage_rounds SET ended_at=? WHERE run_id=?', zip((-1, 0, 'bad'), sys.argv[2:]))
    db.execute('UPDATE usage_rounds SET ended_at=1 WHERE rowid=1')
""", str(usage.usage_db_path(root)), *damaged], check=True)
        with _file_calls() as calls:
            usage.run_owner_usage_maintenance(home, now=now, max_rounds=1)
        costs.append(len(calls))
        with usage.usage_connection(root) as db:
            usage.prune_usage(db, now=now + 1, limit=1)
            assert not db.execute("SELECT 1 FROM usage_rounds WHERE rowid=1").fetchone()
            rows = db.execute("SELECT run_id,ended_at,coverage FROM usage_rounds WHERE run_id IN (?,?,?) "
                              "ORDER BY run_id", damaged).fetchall()
            states.append([(end, status, usage._state(db, "lookup_retry:" + task, {}).get("reason"))
                           for task, end, status in rows])
            _, plans = history._measure_prune(db, now)
            assert not any("SCAN " in plan or "TEMP B-TREE" in plan for plan in plans)
    print(provider, "结束时间与清理", costs, states)
    assert states == [[(end, "error", "invalid_ended_at") for end in (-1, 0, "bad")]] * 2
    assert costs[1] <= costs[0] + 4
