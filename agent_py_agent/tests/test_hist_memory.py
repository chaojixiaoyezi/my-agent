"""按历史规模统计记忆整理实际访问的文件，使用隔离的本地与飞书目录。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta

import pytest

from agent_py_agent.agent.common import tool_output_paths
from agent_py_agent.agent.common.home_paths import owner_run_storage_key
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.memory_store.curator_inputs import _audit_input
from agent_py_agent.agent.settings import AgentConfig


# 函数用途: 让另一进程原子发表文件，避免借用当前进程的写后通知。
def _publish(path, text):
    subprocess.run([sys.executable, "-I", "-c", """
from pathlib import Path
import sys
path = Path(sys.argv[1])
staged = path.with_suffix('.staging')
staged.write_bytes(sys.stdin.buffer.read())
staged.replace(path)
""", str(path)], input=text.encode(), check=True)


_observations = []


# 函数用途: 忽略已打开描述符的包装，避免把一次打开算成两次。
def _record(event, args):
    if _observations and event in ("open", "os.scandir", "os.listdir", "sqlite3.connect") and args:
        if event != "open" or not isinstance(args[0], int):
            _observations[-1].append((event, str(args[0])))


sys.addaudithook(_record)


# 函数用途: 在计量窗口记录文件打开和目录枚举，含用相对目录句柄打开的节点。
@contextmanager
def _file_calls():
    calls = []
    _observations.append(calls)
    try:
        yield calls
    finally:
        _observations.pop()


# 函数用途: 按生产使用的任务键写入散件路径。
def _index(owner, day, task):
    path = owner / "runs" / day.isoformat() / owner_run_storage_key(task) / "work/blobs/tool_outputs/index.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


# 函数用途: 每档均走组合根装配的查询，核对本地日界、跨进程替换、坏行、无时间事件和越界链接。
@pytest.mark.parametrize("kind", ("main", "user"), ids=("local-main", "feishu"))
def test_curator_reads_only_event_tasks(tmp_path, kind, monkeypatch):
    costs, prefixes = [], []
    stamp = datetime.fromisoformat("2026-12-21T01:30:00+11:00")
    day = stamp.astimezone().date()
    for size in (200, 2000):
        base = tmp_path / str(size)
        config = AgentConfig(my_agent_home=str(base / "home"), model_backend="echo", enable_plugins=False,
                             my_agent_owner_provider="local" if kind == "main" else "feishu",
                             my_agent_owner_kind=kind, my_agent_owner_id="main" if kind == "main" else "ou_synthetic")
        with ExitStack() as stack:
            agent = SimpleAgent(config, base / "work")
            stack.callback(agent.tools.close_mcp_clients)
            source = agent.memory_curator.tool_reference_source
            owner = source.owner_root
            for i in range(size):
                _index(owner, day, f"done-{i}").write_text('{"run_id":"old"}\n')
            row = {"kind": "tool_output", "run_id": "live", "path": str(owner / "artifact")}
            events = tuple(_audit_input(dict(event_type="tool_call", tool_call_id=name, task_id="target",
                                             run_id="live", created_at=stamp.isoformat()))
                           for name in ("before", "same", "after"))
            for event, delta in zip(events, (-1, 0, 1), strict=True):
                path = _index(owner, day + timedelta(days=delta), event.task_id)
                path.write_text("{bad row\n" + json.dumps(dict(row, call_id=event.tool_call_id)) + "\n")
            with _file_calls() as calls:
                refs, errors = source.read(events, limit_per_run=10)
            costs.append(len(calls))
            assert not errors and set(refs) == {("live", e.tool_call_id) for e in events}
            _publish(path, json.dumps(dict(row, call_id="new")))
            primary = owner / "blobs/tool_outputs/index.jsonl"
            primary.parent.mkdir(parents=True, exist_ok=True)
            primary.write_text(json.dumps(dict(row, call_id="owner")))
            other = base / "foreign"
            other.write_text(json.dumps(dict(row, call_id="foreign")))
            escape = _index(owner, day, "escape")
            escape.symlink_to(other)
            _index(owner, day + timedelta(days=2), "target").write_text(json.dumps(dict(row, call_id="late")))
            malformed = _audit_input(dict(run_id="live", task_id="old", tool_call_id="owner", created_at="bad"))
            escaped = _audit_input(dict(run_id="live", task_id="escape", tool_call_id="foreign", created_at=stamp.isoformat()))
            refs, errors = source.read((*events, malformed, escaped), limit_per_run=10)
            assert not errors and ("live", "new") in refs and ("live", "owner") in refs
            group = owner / "runs" / day.isoformat()
            seen = []
            original = os.lstat

            # 函数用途: 单独数仍需完整查询的读者对公共日期前缀的重复核验。
            def count_prefix(name, *, dir_fd=None):
                if os.fspath(name) == str(group):
                    seen.append(name)
                return original(name, dir_fd=dir_fd)

            with monkeypatch.context() as scope:
                scope.setattr(os, "lstat", count_prefix)
                roots = list(tool_output_paths._historical_group_roots(group))
            assert len(roots) == size + 2
            prefixes.append(len(seen))
    print(f"{kind} 索引打开和枚举 {costs}，完整查找公共前缀 lstat {prefixes}")
    assert costs[1] <= costs[0] + 2 and costs[1] < 16
    assert prefixes[1] <= prefixes[0] + 2 and prefixes[1] <= 2
    assert ("live", "late") not in refs and ("live", "foreign") not in refs
