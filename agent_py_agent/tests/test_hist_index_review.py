"""工作区日核查的跨周覆盖和独立运行身份。"""
from __future__ import annotations

import json
import subprocess
import sys
from collections import Counter
from dataclasses import replace

import pytest

from agent_py_agent.agent.common import cache_freshness
from agent_py_agent.agent.common.cleanup_calendar import DAY_SECONDS
from agent_py_agent.agent.user_space import home_index_rebuild
from agent_py_agent.agent.user_space.storage_lanes import (
    StorageLaneBudget,
    StorageLaneRequest,
    validate_lane_receipt,
)
from agent_py_agent.tests.test_hist_index import _calls, _home, _references, _seed, _status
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
