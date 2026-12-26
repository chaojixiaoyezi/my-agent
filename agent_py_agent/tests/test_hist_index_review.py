"""工作区日核查的跨周覆盖和独立运行身份。"""
from __future__ import annotations

import json
import subprocess
import sys
from collections import Counter
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import cache_freshness
from agent_py_agent.agent.common.cleanup_calendar import DAY_SECONDS
from agent_py_agent.agent.contracts.protocol_status import SUBAGENT_TERMINAL_STATUSES
from agent_py_agent.agent.memory_archive.agent_run_workspace import _state_payload
from agent_py_agent.agent.memory_archive.task_workspace import subagent_task_workspace_paths
from agent_py_agent.agent.user_space import home_index_rebuild, home_indexes
from agent_py_agent.agent.user_space.storage_lanes import (
    StorageLaneBudget,
    StorageLaneRequest,
    validate_lane_receipt,
)
from agent_py_agent.tests.test_hist_index import _calls, _home, _references, _seed, _state, _status
from agent_py_agent.tests.test_m1_post_storm_quiet import BOTH


# 函数用途: 重建请求与用户对象，只带回协调器上次收到的游标。
def _page(home, day, cursor, limit):
    request = StorageLaneRequest("global_indexes", replace(home), day * DAY_SECONDS, cursor,
                                 StorageLaneBudget(limit, 8388608, None), False, True, None, None)
    receipt = validate_lane_receipt(home_index_rebuild.maintain_home_indexes_lane(request))
    assert receipt["items"] <= limit and receipt["bytes"] <= 8388608
    assert receipt["complete"] or receipt["cursor"] != cursor
    return receipt


# 函数用途: 只走到本轮结束，收集损坏记录的错误码。
def _finish(home, day):
    cursor, errors = {}, []
    for _ in range(512):
        receipt = _page(home, day, cursor, 96)
        errors.extend(error["code"] for error in receipt["errors"])
        if receipt["complete"]:
            assert not receipt["cursor"]
            return errors
        cursor = receipt["cursor"]
    pytest.fail("索引日核查没有走完")


# 函数用途: 模拟旧进程只完成原子状态写入就终止，还没有发布任何位置行。
def _interrupted_publication(path, status):
    payload = json.loads(path.read_bytes())
    payload["status"] = status
    process = subprocess.run([sys.executable, "-I", "-c", """
import os, pathlib, signal, sys
path = pathlib.Path(sys.argv[1])
draft = path.with_suffix('.draft')
draft.write_bytes(sys.stdin.buffer.read())
draft.replace(path)
os.kill(os.getpid(), signal.SIGKILL)
""", path], input=json.dumps(payload).encode(), check=False)
    assert process.returncode == -9


# 函数用途: 分别记录一次固定预算内的文件调用、七天内的覆盖和同日重复工作的代价。
@BOTH
def test_weekly_check_after_only_deep_state_changed(tmp_path, kind, monkeypatch):
    monkeypatch.setattr(cache_freshness, "cache_entry_trustworthy", lambda ns: True)
    reads = Counter()
    read = home_index_rebuild.read_bytes_beneath

    # 函数用途: 同一个状态由任务和主运行各核一次，发布时锁内复读另算。
    def observed(root, relative_parts, *, max_bytes):
        if relative_parts[-1] == "state.json":
            reads[relative_parts[-3]] += 1
        return read(root, relative_parts, max_bytes=max_bytes)

    monkeypatch.setattr(home_index_rebuild, "read_bytes_beneath", observed)
    results = []
    for old in (210, 2100):
        base = tmp_path / str(old)
        home = _home(base, kind)
        active = _seed(home, old)
        assert not _finish(home, 100)
        with _calls(base) as quiet:
            assert not _finish(home, 100)
        day_dir = active.parents[2]
        stamp = cache_freshness.cache_stat_signature(day_dir.stat())
        index = home.global_index_active_tasks_jsonl.read_bytes()
        target, _ = _references(home, f"t{old - 1}", day_dir.name, "done")
        broken, _ = _references(home, f"t{old - 2}", day_dir.name, "done")
        broken.write_bytes(b"{")
        _interrupted_publication(target, "failed")
        assert cache_freshness.cache_stat_signature(day_dir.stat()) == stamp
        assert home.global_index_active_tasks_jsonl.read_bytes() == index
        reads.clear()
        errors, daily = [], []
        for day in range(101, 108):
            before = reads.total()
            if day == 101:
                with _calls(base) as first:
                    # 已提交一片，模拟回执丢失，下一次没有进程内对象和外部游标。
                    _page(home, day, {}, 12)
            errors.extend(_finish(home, day))
            daily.append(reads.total() - before)
        statuses = [_status(home, f"t{old - 1}", phase) for phase in (0, 1)]
        healthy = Counter(reads[f"t{i}"] for i in range(old - 2))
        print(kind, "weekly", old, "quiet", sum(quiet.values()), "slice", sum(first.values()),
              "days", daily, "healthy", healthy, "changed", statuses, "errors", len(errors))
        results.append((old, sum(quiet.values()), sum(first.values()), statuses, healthy, daily,
                        reads[f"t{old}"], errors))
    assert results[1][1] <= results[0][1] + 8
    assert results[1][2] <= results[0][2] + 8
    for old, _, _, statuses, healthy, daily, active_reads, errors in results:
        assert statuses == ["failed", "failed"]
        assert healthy == {2: old - 2}
        assert max(daily) < old and min(daily) > 2
        assert active_reads >= 14
        assert "CANONICAL_INDEX_SOURCE_UNAVAILABLE" in errors


# 函数用途: 用写端的工作区、状态、运行索引三个合同造数，覆盖有日期和默认两种任务根。
def _helper(home, run_id, status, dated_root):
    task_id = "parent" if dated_root else "standalone"
    attrs = {"run_workspace": {"task_root": str(dated_root)}} if dated_root else {}
    task = SimpleNamespace(id=run_id, root_id=task_id, parent_id="root-run", depth=1,
                           status=status, attributes=attrs)
    paths = subagent_task_workspace_paths(home.owner_home_dir / "workspace", task)
    paths.agent_run.root.mkdir(parents=True)
    path = paths.agent_run.state_json
    path.write_text(json.dumps(_state_payload(task, task_id, 100)))
    row = home_indexes._run_payload(home_indexes.RunIndexRef(
        home.owner_id, run_id, task_id, paths.agent_run.root, status,
    ))
    return path, row


# 函数用途: 在父任务的主运行旁登记各类已结束子运行，尾部保留一条可恢复的运行。
def _seed_helpers(home, old):
    home.global_index_dir.mkdir(parents=True)
    parent, pair = _references(home, "parent", "2026-10-02", "done")
    parent.parent.mkdir(parents=True)
    _state(parent, "done")
    home.global_index_active_tasks_jsonl.write_bytes(pair[0])
    statuses = sorted(SUBAGENT_TERMINAL_STATUSES)
    with home.global_index_active_runs_jsonl.open("wb") as stream:
        stream.write(pair[1])
        for n in range(old):
            path, row = _helper(home, f"child-{n}", statuses[n % len(statuses)], parent.parents[1] if n % 2 else None)
            stream.write((json.dumps(row) + "\n").encode())
        active, row = _helper(home, "active", "RUNNING", parent.parents[1])
        stream.write((json.dumps(row) + "\n").encode())
    return parent, path, active


# 函数用途: 使用手动核对的续点只预览或发布待查的子运行。
def _manual(home, offset, apply, commit):
    cursor = json.dumps(dict(owner=home.owner_id, phase=1, offset=offset))
    return home_index_rebuild.reconcile_home_index_page(
        home, owner_id=home.owner_id, apply=apply, cursor=cursor,
        budget=StorageLaneBudget(1, 8192, None), commit_transition=commit,
    )


# 函数用途: 在提交门内让运行换代，拒绝旧投影。恢复正确身份后只发布这一条运行。
def _check_helper_write_gate(home, parent):
    path, row = _helper(home, "gate", "CANCELLED", parent.parents[1])
    source = home.global_index_active_runs_jsonl
    offset = source.stat().st_size
    with source.open("ab") as stream:
        stream.write((json.dumps(dict(row, status="RUNNING")) + "\n").encode())
    before = source.read_bytes()
    state = path.read_bytes()
    assert _manual(home, offset, False, None)["repaired"] == 1
    assert source.read_bytes() == before

    # 函数用途: 模拟读状态和发布之间原路径换成另一代。
    def changed(operation):
        path.write_text(json.dumps(dict(json.loads(state), run_id="gone")))
        return operation()

    report = _manual(home, offset, True, changed)
    assert report["protected"] == 1 and report["effect_outcome"] == "not_started"
    assert source.read_bytes() == before
    path.write_bytes(state)
    assert _manual(home, offset, True, None)["effect_outcome"] == "applied"
    assert json.loads(source.read_bytes()[len(before):])["status"] == "CANCELLED"


# 函数用途: 同日只查未结束的运行，错户、错号、链接不能写回，坏行之后的正确原件仍能被发现。
@BOTH
def test_helpers_keep_their_own_state_and_only_publish_their_run(tmp_path, kind, monkeypatch):
    monkeypatch.setattr(cache_freshness, "cache_entry_trustworthy", lambda ns: True)
    results = []
    for old in (210, 2100):
        base = tmp_path / str(old)
        home = _home(base, kind)
        parent, target, active = _seed_helpers(home, old)
        parent_before = parent.read_bytes()
        tasks = home.global_index_active_tasks_jsonl
        tasks_before = tasks.read_bytes()
        runs = home.global_index_active_runs_jsonl
        initial = _finish(home, 100)
        _interrupted_publication(active, "TIMEOUT")
        before = runs.stat().st_size
        with _calls(base) as calls:
            errors = _finish(_home(base, kind), 100)
        appended = [json.loads(line) for line in runs.read_bytes()[before:].splitlines()]
        repaired = [(r["run_id"], r["task_id"], r["run_path"], r["status"]) for r in appended]
        print(kind, "helpers", old, "calls", sum(calls.values()), "initial/errors", len(initial), len(errors),
              "changes", [(r[0], r[3]) for r in repaired])
        results.append((sum(calls.values()), initial, errors, repaired, active, home, parent, parent_before,
                        target, tasks_before))
    assert results[1][0] <= results[0][0] + 12
    for _, initial, errors, repaired, active, home, parent, parent_before, target, tasks_before in results:
        assert not initial and not errors
        assert repaired == [("active", "parent", str(active.parent), "TIMEOUT")]
        assert not _finish(home, 100)
        _check_helper_write_gate(home, parent)
        runs = home.global_index_active_runs_jsonl
        with runs.open("ab") as stream:
            for field in ("owner_id", "task_id", "run_id", "root_task_id", "link"):
                path, row = _helper(home, field, "FAILED", parent.parents[1])
                if field == "link":
                    path.rename(path.with_suffix(".original"))
                    path.symlink_to(path.with_suffix(".original"))
                else:
                    path.write_text(json.dumps({**json.loads(path.read_bytes()), field: "other"}))
                stream.write((json.dumps(dict(row, status="RUNNING")) + "\n").encode())
        before = runs.stat().st_size
        _interrupted_publication(target, "FAILED")
        damaged = _finish(home, 107)
        assert len(damaged) == 5
        changed = json.loads(runs.read_bytes()[before:])
        assert (changed["run_id"], changed["task_id"], changed["status"]) == (target.parent.name, "parent", "FAILED")
        assert home.global_index_active_tasks_jsonl.read_bytes() == tasks_before
        assert parent.read_bytes() == parent_before
        assert not home.global_index_active_agents_jsonl.exists()
