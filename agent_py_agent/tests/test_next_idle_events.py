"""本机与飞书的旧事件都用真实 SQLite。按已提交事务推进时钟，窗口中插入真实前台登记和保留策略变更。"""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.contracts.storage_lane_budget import STORAGE_LANE_SLICE_MS
from agent_py_agent.agent.local_storage import LocalStore, events, maintenance
from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
from agent_py_agent.agent.user_space import owner_maintenance
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.agent.user_space.storage_migration import foreground_activity

KEPT_VIEW = False


@pytest.mark.parametrize("kind", ("main", "feishu"))
@pytest.mark.parametrize("count", (177_000, 1_770_000))
def test_event_lane_commits_yields_and_reloads_policy(tmp_path, monkeypatch, kind, count, capsys):
    identity = OwnerIdentity.local_main() if kind == "main" else OwnerIdentity.provider_user("feishu", "quiet")
    home = home_paths_with_owner(home_paths(tmp_path), resolve_owner_home(tmp_path, identity))
    store = LocalStore(home.owner_data_dir / "local_store" / "local.db")
    policy = home.owner_retention_json
    policy.write_text(json.dumps(MemoryRetentionPolicy().to_dict()))
    with store._connection() as db:
        # 分批提交，让原 WAL 自动检查点和回绕生效，避免用一次百万行提交模拟长期存量。
        for start in range(0, count, 5000):
            db.execute("""WITH RECURSIVE old(n) AS (VALUES(?) UNION ALL SELECT n+1 FROM old WHERE n<?)
                INSERT INTO events(event_id,event_type,created_at) SELECT printf('e-%08d',n),'past',1 FROM old""",
                       (start + 1, min(start + 5000, count)))
            db.commit()

    def run():
        return owner_maintenance._run_owner_event_slice(
            home, now=time.time(), cursor=None, config=SimpleNamespace(retention_scan_slice_ms=STORAGE_LANE_SLICE_MS))

    # 三拍实钟样本，另按事务完成数推进时钟，机器负载不参与批次数断言。
    samples = []
    for _ in range(3):
        begin = time.monotonic()
        real = run()
        assert real.get("partial"), real
        samples.append((real["deleted_db"], round((time.monotonic() - begin) * 1000, 2)))
    first = sum(row[0] for row in samples)
    original = maintenance._event_step_transaction
    stamp, batches = [begin], []
    clock = SimpleNamespace(monotonic=lambda: stamp[0], time=time.time, time_ns=time.time_ns, perf_counter=time.perf_counter)
    for module in (maintenance, events, owner_maintenance):
        monkeypatch.setattr(module, "time", clock)
    mode = "expiry"

    def track(*args, **kwargs):
        result = original(*args, **kwargs)
        if result is not None:
            selected, deleted, _ = result
            assert selected == len(deleted) <= 16
            batches.append(selected)
            if mode == "expiry" and len(batches) == 48:
                stamp[0] += STORAGE_LANE_SLICE_MS / 1000
            if mode == "arrival":
                # 本批提交后另一个写者可零等待取得写权，且短请求结束也不能恢复旧窗口。
                with foreground_activity(), closing(sqlite3.connect(store.db_path, timeout=0)) as writer:
                    writer.execute("BEGIN IMMEDIATE")
                    writer.rollback()
            if mode == "hold":
                policy.write_text(json.dumps(MemoryRetentionPolicy(legal_hold=True).to_dict()))
        return result

    monkeypatch.setattr(maintenance, "_event_step_transaction", track)
    # 另一户持续占用前台时，连续两轮都应能各提交首批，不能开始加跑。
    with foreground_activity():
        for _ in range(2):
            busy = run()
            assert batches == [16] and busy["deleted_db"] == 16
            assert busy["partial"] and busy["deferred_reason"] == "foreground"
            first += busy["deleted_db"]
            batches.clear()
        with events.event_maintenance_slice(stamp[0] + STORAGE_LANE_SLICE_MS / 1000):
            done = store.prune_events_step(before=1, idle=owner_maintenance._event_idle_check())
        assert batches == [0] and not done["partial"] and "deferred_reason" not in done
        batches.clear()
    sliced = run()
    with capsys.disabled():
        print("events", kind, count, "batches", len(batches), "deleted", sliced.get("deleted_db"),
              "real", samples, flush=True)
    assert sliced["deleted_db"] == sum(batches) == 48 * 16
    assert sliced["partial"] and sliced["deferred_reason"] == "budget_exhausted"
    mode = "arrival"
    batches.clear()
    yielded = run()
    assert batches == [16] and yielded["deferred_reason"] == "foreground"
    mode = "hold"
    batches.clear()
    vetoed = run()
    assert batches == [16] and vetoed["reason"] == "legal_hold"
    assert vetoed["deleted_db"] == 16
    with store._connection() as db:
        assert db.execute("SELECT (SELECT min(seq) FROM events),(SELECT max(seq) FROM events)").fetchone()[:] == (first + 16 * 50 + 1, count)
