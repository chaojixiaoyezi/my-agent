"""监控记账只访问本轮可能落盘的日期和目录，历史数量不影响查找。"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from datetime import date, datetime, timedelta
from uuid import uuid4

import pytest

from agent_py_agent.agent.assets.usage_store import collect_round_calls
from agent_py_agent.tests.test_asset_usage_store import BASE, _iso, _owners
from agent_py_agent.tests.test_fc_owner_idle_calls import _count_owner_fs_calls

# measured: 固定在本地正午，避免午夜执行测试时十秒轮次跨日，多出第四个候选日期。
ROUND_START_SECONDS = datetime.fromtimestamp(BASE).replace(hour=12, minute=0, second=0, microsecond=0).timestamp()


# 函数用途: 按 1208 写端的目录合同造存量，避免读写双方同时改错仍能通过。
def _index(home, run_id, offset):
    day = date.fromtimestamp(ROUND_START_SECONDS) + timedelta(days=offset)
    key = hashlib.sha256(run_id.encode("utf-8")).hexdigest()[:24]
    return home.owner_runs_dir / day.isoformat() / key / "work" / "blobs" / "tool_outputs" / "index.jsonl"


# 函数用途: 写入以调度轮次为任务、以实际执行为运行的工具事实。
def _row(run_id, call_id):
    return json.dumps({"kind": "tool_call", "tool": "run_command", "task_id": run_id, "run_id": f"arun-{run_id}",
                       "call_id": call_id, "parameters": {"command": "pwd"}, "tool_process": {"exit_code": 0},
                       "created_at": _iso(ROUND_START_SECONDS + 1)}) + "\n"


# 函数用途: 把无关历史分散到同样的三个日期下，每个目录都有可读的工具输出索引。
def _history(home, count):
    for number in range(count):
        run_id = f"srun_{uuid4().hex}"
        path = _index(home, run_id, number % 3 - 1)
        path.parent.mkdir(parents=True)
        path.write_text(_row(run_id, f"old-{number}"), encoding="utf-8")


# 函数用途: 计入打开失败的候选和目录枚举，只放行本轮相邻三天的三个准确文件名。
def _lookup(home, run_id):
    rounds = [{"run_id": run_id, "started_at": ROUND_START_SECONDS, "ended_at": ROUND_START_SECONDS + 10}]
    with _count_owner_fs_calls(home.owner_runs_dir) as visits:
        found, unreadable, _marks, deferred = collect_round_calls(home.owner_home_dir, rounds)
    assert not unreadable and not deferred
    assert len(visits) == 3, (len(visits), visits[:5])
    assert set(visits) == {f"open:{_index(home, run_id, day)}" for day in (-1, 0, 1)}
    return [call["call_id"] for call in found[run_id]]


@pytest.mark.parametrize("kind", ["local", "feishu"])
@pytest.mark.parametrize("count", [200, 2000])
# 函数用途: 前一天、当天和后一天分别命中，坏行不遮住健康行，独立写端后补的行也能读到。
def test_only_the_rounds_own_folder_is_read(tmp_path, kind, count):
    home = _owners(tmp_path)[kind]
    _history(home, count)
    for offset in (-1, 0, 1):
        run_id = f"srun_{uuid4().hex}"
        path = _index(home, run_id, offset)
        path.parent.mkdir(parents=True)
        path.write_text('{"task_id":"' + run_id + '"\n' + _row(run_id, "first"), encoding="utf-8")
        assert _lookup(home, run_id) == ["first"]
        subprocess.run([sys.executable, "-I", "-c",
                        "import sys\nwith open(sys.argv[1], 'a', encoding='utf-8') as f: f.write(sys.stdin.read())",
                        str(path)], input=_row(run_id, "later"), text=True, check=True)
        assert _lookup(home, run_id) == ["first", "later"]
