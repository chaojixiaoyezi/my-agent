"""两档历史下复核调度目录、空工作区和无关发布记录的实际成本。"""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from contextlib import closing

import pytest

from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.agent.common import step_looks
from agent_py_agent.agent.conversation.models import WakeSignal
from agent_py_agent.agent.user_space import home_indexes
from agent_py_agent.tests import test_hist_index as indexes
from agent_py_agent.tests.test_hist_memory import _file_calls, _publish
from agent_py_agent.tests.test_m1_post_storm_quiet_r2 import _directories, _looks


# 函数用途: 走完真实分页，不能因首片尚未覆盖全部就把队列看成空闲。
def _schedule(home, root):
    for _ in range(256):
        answer = discovery.owner_wake_schedule(home.owner_home_dir, home.owner_id, root)
        if answer[0]:
            return answer
    pytest.fail("调度目录没有走到末页")


# 函数用途: 终态增加十倍也只查一次各来源，坏行不得证明空闲，其他进程修复后要能看见新唤醒。
@pytest.mark.parametrize("kind", ["main", "user"])
def test_schedule_leaf_cost(tmp_path, monkeypatch, kind):
    visits = []
    for count in (200, 2000):
        home = indexes._home(tmp_path / str(count), kind)
        root = _directories(home.owner_home_dir)
        folder = root / "wake_queue/normal"
        for number in range(count):
            row = WakeSignal(str(number), "old", status="handled", handled_at=1)
            (folder / f"{number}.json").write_text(json.dumps(row.to_dict()))
        assert _schedule(home, root) == (True, False, None)
        with monkeypatch.context() as patch, step_looks.one_step():
            seen = _looks(patch, home.owner_home_dir)
            assert discovery.owner_wake_schedule(home.owner_home_dir, home.owner_id, root, advance=False) == (
                True, False, None)
            visits.append((len(seen), sum(target == str(folder) for _, target in seen)))
        # 紧急目录排在普通目录之前，损坏时必须撤回原有的空闲证明。
        fresh = root / "wake_queue/urgent/new.json"
        fresh.write_text("{")
        assert discovery.owner_wake_schedule(home.owner_home_dir, home.owner_id, root) == (False, False, None)
        _publish(fresh, json.dumps(WakeSignal("new", "active").to_dict()))
        assert _schedule(indexes._home(tmp_path / str(count), kind), root) == (True, True, None)
    print("调度总调用与普通队列查验", kind, visits)
    assert visits[1][0] <= visits[0][0] + 1
    assert [entry[1] for entry in visits] == [1, 1]


# 函数用途: 已结执行不需要空投影，首条工作区发布后按原协议对账，重启仍能复核未结状态。
@pytest.mark.parametrize("kind", ["main", "user"])
def test_empty_workspace_sources(tmp_path, kind):
    costs, created = [], []
    for count in (200, 2000):
        base = tmp_path / str(count)
        home = indexes._home(base, kind)
        home.owner_home_dir.mkdir(parents=True)
        home.global_index_dir.mkdir()
        home.global_index_active_tasks_jsonl.touch()
        home.global_index_active_runs_jsonl.touch()
        history = home.owner_home_dir / "runs/2026-10-01"
        history.mkdir(parents=True)
        for number in range(count):
            state = history / str(number) / "work/state.json"
            state.parent.mkdir(parents=True)
            indexes._state(state, "done")
        with _file_calls() as calls:
            page = indexes._page(home, {})
        costs.append(len(calls))
        assert page["complete"] and not page["errors"]
        db = home.global_index_dir / "workspace_checks.sqlite3"
        created.append(db.exists())
        moved = base / "moved"
        home.global_index_dir.rename(moved)
        home.global_index_dir.symlink_to(moved, target_is_directory=True)
        rejected = indexes._page(home, {})
        assert rejected["errors"] and not db.exists()
        home.global_index_dir.unlink()
        moved.rename(home.global_index_dir)
        active = indexes._seed(home, count)
        assert not any(r["errors"] for r in indexes._round(home))
        assert db.is_file()
        indexes._state(active, "done")
        indexes._round(indexes._home(base, kind))
        assert [indexes._status(home, f"t{count}", phase) for phase in (0, 1)] == ["done", "done"]
    print("空工作区调用与提前建库", kind, costs, created)
    assert costs[1] <= costs[0] + 2 and created == [False, False]


# 函数用途: 缺席的任务不新建无用定位库，跨进程追加包含坏行和目标时仍沿原分片追平。
@pytest.mark.parametrize("kind", ["main", "user"])
def test_unrelated_task_publications(tmp_path, kind):
    costs, created = [], []
    for count in (5000, 50000):
        home = indexes._home(tmp_path / str(count), kind)
        home.owner_home_dir.mkdir(parents=True)
        home.global_index_dir.mkdir()
        scope = home_indexes.task_ref_lookup_scope(home)
        pending = {"later"}
        source = scope.source
        other = json.dumps(dict(owner_id=home.owner_id, task_id="unrelated", task_path="tasks/old/item"))
        source.write_text(other + "\n")
        home_indexes.maintain_task_refs(scope, pending)
        created.append(scope.projection.exists())
        with source.open("a") as stream:
            for number in range(count):
                stream.write(json.dumps(dict(owner_id=home.owner_id, task_id=f"done-{number}",
                                             task_path="tasks/old/item", status="done")) + "\n")
        target = dict(owner_id=home.owner_id, task_id="later", task_path="tasks/new/item")
        subprocess.run([sys.executable, "-I", "-c",
                        "import sys\nwith open(sys.argv[1], 'ab') as out: out.write(sys.stdin.buffer.read())",
                        str(source)], input=("{bad\n" + json.dumps(target) + "\n").encode(), check=True)
        for _ in range(count // 128 + 2):
            answer = home_indexes.maintain_task_refs(scope, pending)
            if answer is not None:
                break
        assert answer["later"]["paths"] == [target["task_path"]]
        assert answer["later"]["coverage"]["index_errors_total"] == 1
        with _file_calls() as calls:
            observed = home_indexes.maintain_task_refs(home_indexes.task_ref_lookup_scope(home), pending)
        costs.append(len(calls))
        assert observed["later"]["paths"] == [target["task_path"]]
        assert observed["later"]["coverage"]["index_records_read"] == 0
        with closing(sqlite3.connect(scope.projection.as_uri() + "?mode=ro", uri=True)) as conn:
            plans = [r[3] for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT path,origin FROM task_refs WHERE owner_id=? AND task_id=? "
                "ORDER BY origin DESC LIMIT 17", (home.owner_id, "later"))]
        assert any("SEARCH task_refs" in plan for plan in plans)
    print("定位调用与提前建库", kind, costs, created, plans)
    assert costs[1] <= costs[0] + 2 and created == [False, False]


# 函数用途: 范围内只有一行时仍要做全文匹配，但不应为排序读取文档长度或重新枚举范围。
@pytest.mark.parametrize("kind", ["main", "user"])
def test_single_candidate_fts(tmp_path, monkeypatch, kind):
    from agent_py_agent.agent.memory_store.jsonl import JsonlMemory, MemoryRecord
    from agent_py_agent.agent.memory_store.read_index import MemoryReadIndex

    costs, ranking_reads = [], []
    for count in (200, 2000):
        home = indexes._home(tmp_path / str(count), kind)
        path = home.owner_home_dir / "memory/long_term/memory.jsonl"
        path.parent.mkdir(parents=True)
        with path.open("w", encoding="utf-8") as stream:
            for number in range(count + 1):
                current = number == count
                record = MemoryRecord("user", "orchard orange" if current else "orchard pear",
                                      kind="fact", entry_id=f"id-{number}", attributes={
                                          "scope_type": "project",
                                          "scope_key": "project:current" if current else "project:other",
                                      })
                stream.write(record.to_json() + "\n")
        memory = JsonlMemory(path)
        memory.migrate_tiers()
        for _ in range(count // 1000 + 1):
            coverage = memory.rebuild_read_index()
        assert coverage["status"] == "complete"
        index = MemoryReadIndex(path)
        connect = index._connect
        statements = []
        steps = 0

        # 函数用途: 在实际读连接上一起计入 SQLite 为倒排检索执行的内部语句。
        def tick():
            nonlocal steps
            steps += 1
            return 0

        # 函数用途: 按原只读方式打开，记录匹配和排序的真实工作量。
        def measured():
            conn = connect()
            conn.set_trace_callback(statements.append)
            conn.set_progress_handler(tick, 1)
            return conn

        with monkeypatch.context() as patch:
            patch.setattr(index, "_connect", measured)
            scopes = {("project", "project:current")}
            rows, report = index.query("orchard", scopes=scopes, limit=1)
            assert not report["result_truncated"] and [row["id"] for row in rows] == [f"id-{count}"]
            hit = steps
            assert index.query("pear", scopes=scopes, limit=1)[0] == []
        costs.append((hit, steps - hit))
        ranking_reads.append(sum("entries_fts_docsize" in sql for sql in statements))
        assert sum("entries_fts MATCH" in sql for sql in statements) == 2
    print("单行全文命中与落空、排序读取", kind, costs, ranking_reads)
    assert ranking_reads == [0, 0]
    assert all(large <= small + 25 for small, large in zip(*costs, strict=True))
