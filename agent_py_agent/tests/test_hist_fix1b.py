"""第二段回归。用相同待办核验两种用户和十倍历史的工作量。"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent_py_agent.agent.assets import usage_store as usage
from agent_py_agent.agent.local_storage import segment_store
from agent_py_agent.agent.local_storage.segment_store import SegmentStore
from agent_py_agent.agent.memory_archive import control_plane
from agent_py_agent.agent.memory_store.curator_inputs import _audit_input
from agent_py_agent.agent.user_space import home_indexes
from agent_py_agent.tests import test_fr_monitor_run_pack as packing
from agent_py_agent.tests import test_hist_fix1 as first
from agent_py_agent.tests import test_hist_usage as history
from agent_py_agent.tests.test_hist_memory import _file_calls, _publish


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


# 函数用途: 重新开账读取覆盖、可见调用和去重后的指纹次数。
def _account(root, task):
    with usage.usage_connection(root) as db:
        row = db.execute("SELECT coverage,tool_calls FROM usage_rounds WHERE run_id=?", (task,)).fetchone()
        seen = db.execute("SELECT count(*) FROM usage_invocations WHERE run_id=?", (task,)).fetchone()[0]
        recorded = db.execute("SELECT sum(count) FROM run_asset_usage WHERE run_id=? AND kind='fingerprint'",
                              (task,)).fetchone()[0]
        return (*row, seen, recorded)


# 函数用途: 公共记录先到，旧目录的绑定晚到。跨拍换掉一条公共记录，另一条在两个来源重复出现。
@pytest.mark.parametrize("provider", ["local", "feishu"])
def test_partial_sources(tmp_path, provider):
    now = time.time()
    costs, states = [], []
    for count in (5000, 50000):
        home = history._home(tmp_path / str(count), provider)
        root = home.owner_home_dir
        history._seed_usage(home, count, now)
        task = history._pending(root, 50001, now, "echo previous_command_123")["run_id"]
        folder = root / "tasks/2024-01-01/历史任务"
        owner = home.owner_id or "local/main"
        first._tool_record(root, folder, task, owner, now)
        public = root / "blobs/tool_outputs/index.jsonl"
        original = public.read_text()
        anonymous = json.loads(original)
        del anonymous["call_id"]
        unnamed = json.dumps(anonymous) + "\n"
        public.write_text(original + json.dumps(dict(json.loads(original), call_id="rotated")) + "\n" + unnamed * 2)
        index = folder / "work/blobs/tool_outputs/index.jsonl"
        row = json.loads(index.read_text().splitlines()[-1])
        row["call_id"] = "later"
        index.write_text("{broken\n" + original + unnamed + json.dumps(row) + "\n")
        with _file_calls() as calls:
            start = usage.run_owner_usage_maintenance(home, now=now, max_rounds=1)
        costs.append(len(calls))
        snapshot = _account(root, task)
        usage.run_owner_usage_maintenance(home, now=now + 1, max_rounds=1)
        assert snapshot == _account(root, task)
        with usage.usage_connection(root) as db:
            assert "previous_command_123" not in str(usage._state(db, "lookup_retry:" + task, {}))
        _publish(public, "")
        _publish(home.global_index_active_tasks_jsonl, json.dumps({
            "task_id": task, "owner_id": owner, "task_path": str(folder)}) + "\n")
        usage.run_owner_usage_maintenance(home, now=now + 899, max_rounds=1)
        assert snapshot == _account(root, task)
        settled = usage.run_owner_usage_maintenance(home, now=now + 900, max_rounds=1)
        again = usage.run_owner_usage_maintenance(home, now=now + 901)
        states.append((start["partial"], snapshot, settled["partial"], _account(root, task), again["calls"]))
    print(provider, "轮次来源", costs, states)
    assert states == [(True, ("pending", 4, 4, 4), False, ("complete", 5, 5, 5), 0)] * 2
    assert costs[1] <= costs[0] + 4


# 函数用途: 大发布账尚未追平时只读，既有维护补齐后再查，另一进程换代后同样不能冒用旧投影。
@pytest.mark.parametrize("channel", ["tui", "feishu"])
def test_curator_read_only(tmp_path, channel):
    now = time.time()
    costs, states = [], []
    for count in (5000, 50000):
        case = first._session(tmp_path / str(count), channel)
        home = case.agent.home_paths
        root = home.owner_home_dir
        task = f"srun_{50001:032x}"
        folder = root / "tasks/2024-01-01/已完成"
        owner = home.owner_id or "local/main"
        first._tool_record(root, folder, task, owner, now)
        source = case.agent.memory_curator.tool_reference_source
        stamp = datetime.fromtimestamp(now).isoformat()
        run_id = "run-" + task
        event = _audit_input(dict(event_type="tool_call", tool_call_id=task, task_id=task,
                                  run_id=run_id, created_at=stamp))
        publisher = home.global_index_active_tasks_jsonl
        record = json.dumps({"task_id": task, "owner_id": owner, "task_path": str(folder)}) + "\n"
        prefix = "".join(json.dumps({"task_id": f"dead-{i}", "owner_id": owner, "task_path": "tasks/old/x"})
                         + "\n" for i in range(count))
        _publish(publisher, prefix + record)
        scope = home_indexes.task_ref_lookup_scope(root)
        with (patch.object(home_indexes, "task_ref_projection", wraps=home_indexes.task_ref_projection) as writes,
              _file_calls() as calls):
            answer = control_plane.query_tool_output_refs_for_runs(root, run_ids=(run_id,), limit_per_run=4,
                                                                  tasks=((task, stamp),))
            refs, errors = source.read((event,), limit_per_run=4)
        costs.append(len(calls))
        assert not refs
        states.append((writes.call_count, scope.projection.exists(), answer["ok"], answer.get("error_code"),
                       [error["error_code"] for error in errors]))
        _publish(publisher, record)
        facts = usage.round_facts({"run_id": task, "job_id": "watch", "started_at": now - 2,
                                   "ended_at": now, "status": "done"})
        with usage.usage_connection(root) as db:
            usage._insert_pending(db, facts, now=now)
        assert usage.run_owner_usage_maintenance(home, now=now)["calls"] == 1
        refs, errors = source.read((event,), limit_per_run=4)
        assert (run_id, task) in refs and not errors
        _publish(publisher, prefix + record)
        with patch.object(home_indexes, "task_ref_projection", wraps=home_indexes.task_ref_projection) as stale:
            refs, errors = source.read((event,), limit_per_run=4)
        assert not refs
        states[-1] += (stale.call_count, [error["error_code"] for error in errors])
        case.agent.tools.close_mcp_clients()
    print(channel, "策展只读", costs, states)
    code = "TOOL_INDEX_LOCATION_INCOMPLETE"
    assert states == [(0, False, False, code, [code], 0, [code])] * 2
    assert costs[1] <= costs[0] + 4


# 函数用途: 只运行普通副本，旧登记换代后只复核改动项，失去原件证据时留待下一拍核实。
@pytest.mark.parametrize("provider", ["local", "feishu"])
def test_changed_copy(tmp_path, provider):
    now = time.time()
    costs, states = [], []
    for count in (5000, 50000):
        home = history._home(tmp_path / str(count), provider)
        root = home.owner_home_dir
        history._seed_usage(home, count, now)
        directory = history._assets(root, "script", count // 25)
        target = directory / "item00001/main.py"
        earlier, copy = root / "old_copy.py", root / "other_copy.py"
        earlier.write_bytes(target.read_bytes())
        copy.write_bytes(target.read_bytes())
        rounds = [history._pending(root, n, now, f"python3 {path}")
                  for n, path in enumerate((earlier, copy, copy), 50001)]
        tasks = [item["run_id"] for item in rounds]
        scripts = usage._PassScripts(root)
        reads = []
        for item in rounds:
            with _file_calls() as calls:
                outcome = usage.extract_rounds(root, [item], now=now, allow_full_scan=True, scripts=scripts)
            reads.append(sum(event == "open" and Path(name).suffix == ".py" for event, name in calls))
            if len(reads) == 1:
                first._edit_scripts((target, copy))
            elif len(reads) == 2:
                target.rename(target.with_suffix(".offline"))
        costs.append(reads)
        with usage.usage_connection(root) as db:
            rows = db.execute("SELECT run_id,asset_id,content_sha256 FROM usage_invocations WHERE run_id IN (?,?,?) "
                              "ORDER BY run_id", tasks).fetchall()
            status = usage._state(db, "lookup_retry:" + tasks[2], {}).get("reason")
            states.append(([(r[1], r[2] == hashlib.sha256(path.read_bytes()).hexdigest())
                            for r, path in zip(rows, (earlier, copy, copy), strict=True)],
                           outcome["deferred"] == tasks[2:], status))
        target.with_suffix(".offline").rename(target)
        recovered = usage.run_owner_usage_maintenance(home, now=now + 1)
        with usage.usage_connection(root) as db:
            asset = db.execute("SELECT asset_id FROM usage_invocations WHERE run_id=?", (tasks[2],)).fetchone()[0]
        states[-1] += (recovered["rounds"], asset)
    print(provider, "仅副本反查", costs, states)
    assert states == [([("item00001", True), ("item00001", True), ("", True)], True,
                       "script_attribution_unverified", 1, "item00001")] * 2
    assert costs[0] == costs[1] and costs[0][1:] == [2, 0]


# 函数用途: 走真实工作区写端和整目录月包退役，按原始字节门槛分别验证散件与包内成员。
@pytest.mark.parametrize("provider", ["local", "feishu"])
def test_packed_budget(tmp_path, provider):
    costs, states = [], []
    for count in (5000, 50000):
        env = packing.env.__wrapped__(tmp_path / str(count), SimpleNamespace(param=provider))
        now = time.time()
        big, small = (packing._run(env, n) for n in (50001, 50002))
        first._locations(env.root, count, dict((big, small)))
        rounds = []
        size = 1024 * 1024
        for task, folder in (big, small):
            path = folder / "work/blobs/tool_outputs/index.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            row = json.dumps({"kind": "tool_call", "task_id": task, "call_id": task, "tool": "run_command",
                              "parameters": {"command": "pwd"}, "created_at": now}).encode() + b"\n"
            raw = b"{broken\n" + row
            if task == big[0]:
                other = json.dumps({"kind": "tool_call", "task_id": "inactive", "tool": "scripts"}).encode() + b"\n"
                raw = other * ((size - len(raw)) // len(other)) + raw
                raw = b" " * (size - len(raw)) + raw
            _publish(path, raw.decode())
            rounds.append({"run_id": task, "started_at": now - 3, "ended_at": now})
        original = SegmentStore.read
        opened = []

        # 函数用途: 只计实际取大索引正文，不把读取任务状态和清单混算在内。
        def read(store, key, revision):
            if key == (big[1] / "work/blobs/tool_outputs/index.jsonl").relative_to(env.root).as_posix():
                opened.append(key)
            return original(store, key, revision)

        # 函数用途: 记录两个任务的调用数、延期范围和大索引正文读取次数。
        def inspect(allow_full_scan, deadline, threshold):
            opened.clear()
            found, errors, _, deferred = usage.collect_round_calls(
                env.root, rounds, allow_full_scan=allow_full_scan, deadline=deadline, track_bytes=threshold)
            assert not errors
            return (len(found[big[0]]), len(found[small[0]]), big[0] in deferred, small[0] in deferred, len(opened))

        loose = inspect(False, None, size)
        assert packing._page(env)["packed_runs"] == 2
        assert not any(folder.exists() for _, folder in (big, small))
        with patch.object(SegmentStore, "read", read):
            with (patch.object(segment_store, "read_frame", wraps=segment_store.read_frame) as frames,
                  _file_calls() as calls):
                denied = inspect(False, None, size)
            costs.append(len(calls))
            largest = max(call.args[3] for call in frames.call_args_list)
            expired = inspect(True, 0, size)
            # 预算在读大帧期间耗尽，正文不能按读完入账。
            clock = SimpleNamespace(time=time.time, monotonic=lambda: float(len(opened)))
            with patch.object(usage, "time", clock):
                interrupted = inspect(True, 1, size)
            allowed = inspect(True, None, size)
            below = inspect(False, None, size + 1)
        states.append((loose, denied, expired, allowed, below, largest < size, interrupted[0::2]))
    print(provider, "归档预算", costs, states)
    deferred = (0, 1, True, False, 0)
    complete = (1, 1, False, False, 1)
    assert states == [(deferred, deferred, (0, 0, True, True, 0), complete, complete, True, (0, True, 1))] * 2
    assert costs[1] <= costs[0] + 4
