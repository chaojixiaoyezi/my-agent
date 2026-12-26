"""合成已结束历史。逻辑钟只制造交错，验收数实际启动的工作。"""
import sqlite3
from collections import OrderedDict
from contextlib import closing
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import owner_wake_discovery as wake
from agent_py_agent.agent.gateway_parts import owner_retention as retire
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.tests.support.slice_clock import product_clock as product_clock


# 函数用途: 在两条路径的真实运行表放入已关闭的任务。
@pytest.fixture(params=[(p, n) for p in ("local/main", "providers/feishu/users/one") for n in (5000, 50000)])
def history(tmp_path, request):
    home = tmp_path / "owners" / request.param[0]
    RuntimeRepository(home / "runtime.db", instance_id="synthetic")
    with closing(sqlite3.connect(home / "runtime.db")) as db, db:
        db.execute("""WITH RECURSIVE past(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM past WHERE i<?)
                      INSERT INTO task_runs(task_run_id,task_id,status,created_at,updated_at,closed_at)
                      SELECT 'r'||i, 't'||i,'completed',i,i,i FROM past""", (request.param[1],))
    return home


# 函数用途: 跨过片末的那一户要能退，下一户下片才开始。
def test_finish_started_owner(history, monkeypatch, product_clock):
    checked = []
    original = wake._runtime_retirement_present

    # 函数用途: 只在已经进了一户之后用完本批时间。
    def visit(home, read):
        checked.append(home)
        product_clock.now += 1
        return original(home, read)

    monkeypatch.setattr(wake, "_runtime_retirement_present", visit)
    agent = SimpleNamespace(home_paths=SimpleNamespace(owner_home_dir=history))
    rows = [retire._OwnerIdleObservation(None, (i,), (i,), agent, agent, 0, 1, False) for i in range(2)]
    expected = list(rows)
    released = []
    for _ in range(2):
        released.extend(retire._verify_owner_retirement(rows, OrderedDict())[0])
    assert (len(checked), len(released)) == (2, 2)
    assert released == expected


# 函数用途: 损坏的调度记录留在池内，复查越等越久，收到活动立即再核实。
def test_retire_stalled_owner(history, product_clock):
    ledger = history / "data/scheduler/store.json"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_bytes(b"{")
    agent = SimpleNamespace(home_paths=SimpleNamespace(owner_home_dir=history))
    key = ("local", "main", "main") if history.name == "main" else ("feishu", "user", history.name)
    activity = {key: product_clock.now}
    pool = SimpleNamespace(idle_scan_count=lambda: 1, scan_idle=lambda now: (key, (key, agent, 0)))
    supervisor = SimpleNamespace(_owner_pool=pool, _curator_inflight={}, _active_threads_for_owner=lambda identity: False,
                                 _registry=SimpleNamespace(_activity_at=activity))
    state = retire._OwnerRetireMaintenance(None)

    # 函数用途: 走真实的筛选和取证两步。
    def step():
        rows = retire._scan_owner_retirement(supervisor, state, 60, product_clock.now)
        return len(rows), len(retire._verify_owner_retirement(rows, state.kept_until)[0])

    calls = []
    for tick in range(120):
        product_clock.now += retire._OWNER_RETIRE_PERIOD_SECONDS
        visits, released = step()
        assert not released
        if visits:
            calls.append(tick)
    ledger.unlink()
    activity[key] = product_clock.now
    assert step() == (1, 1)
    assert 2 <= len(calls) <= 24
    assert calls[-1] - calls[-2] > calls[1] - calls[0]
