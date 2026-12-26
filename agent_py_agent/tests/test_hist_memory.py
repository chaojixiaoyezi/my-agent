"""按历史规模统计记忆整理实际访问的文件，使用隔离的本地与飞书目录。"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from agent_py_agent.agent.common import tool_output_paths
from agent_py_agent.agent.common.home_paths import owner_run_storage_key
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.memory_store import candidates
from agent_py_agent.agent.memory_store.candidate_ledger import (
    CandidateRows,
    candidate_record_path,
    candidate_records_directory,
    manifest_text,
    read_manifest,
    seal_cleanup,
)
from agent_py_agent.agent.memory_store.curator_inputs import _audit_input
from agent_py_agent.agent.memory_store.retention_scan_budget import RETENTION_SCAN_SLICE_ENTRIES
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.tests.test_memory_candidates import candidate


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


# 函数用途: 忽略已打开描述符的包装，避免把一次打开算成两次；进程定时数自己的句柄表也不是读历史。
def _record(event, args):
    if _observations and event in ("open", "os.scandir", "os.listdir", "sqlite3.connect") and args:
        if args[0] != "/dev/fd" and (event != "open" or not isinstance(args[0], int)):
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
            # 换代后旧调用和越界链接都未核实，已找到的引用仍须返回。
            assert [(item["task_id"], item["error_code"]) for item in errors] == [
                (task, "TOOL_INDEX_LOCATION_INCOMPLETE") for task in ("escape", "target")]
            assert ("live", "new") in refs and ("live", "owner") in refs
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


# 函数用途: 用旧版同一份账本规划器写节点，最后由独立进程换头，不经过新版维护入口。
def _publish_old_plan(rows):
    root, writes, cleanup = rows.plan()
    cleanup = seal_cleanup(writes, cleanup)
    directory = candidate_records_directory(rows.path)
    for name, raw in writes.items():
        target = candidate_record_path(directory, name)
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            target.write_bytes(raw)
    _publish(rows.path, manifest_text(root, len(rows), cleanup))


# 函数用途: 以固定时钟生成真实审核终态。
def _finished(row, now):
    return replace(candidates._transition_candidate(row, "rejected", reviewer="test"), updated_at=now.isoformat())


# 函数用途: 用新实例逐片接管旧库；两种规模都检查不重复访问已覆盖正文。
def _take_over(path, size, now):
    bodies = set()
    for _ in range(2 + size // RETENTION_SCAN_SLICE_ENTRIES):
        with _file_calls() as calls:
            assert candidates.CandidateService(path).compact_terminal_candidates(now=now) == 0
        opened = {name for event, name in calls if event == "open" and name.endswith(".row")}
        assert not bodies.intersection(opened)
        bodies.update(opened)
        if not opened or len(bodies) >= size:
            return
    pytest.fail("旧库的候选核验没有结束")


# 函数用途: 只终止本测试的独立写者，不让异常处理或退出清理掩盖落盘次序。
def _stop_at_head(path, now, stage):
    result = subprocess.run([sys.executable, "-c", """
import os, signal, sys
from datetime import datetime
from pathlib import Path
from agent_py_agent.agent.memory_store import candidates
path = Path(sys.argv[1])
publish = candidates.write_private_text_file_atomic_unlocked

# 函数用途: 在真实清单发表边界前或后退出。
def interrupt(target, text):
    assert target == path
    if sys.argv[3] == "after":
        publish(target, text)
    if hasattr(signal, "SIGKILL"):
        os.kill(os.getpid(), signal.SIGKILL)
    os._exit(73)

candidates.write_private_text_file_atomic_unlocked = interrupt
candidates.CandidateService(path).compact_terminal_candidates(now=datetime.fromisoformat(sys.argv[2]))
""", str(path), now.isoformat(), stage], check=False)
    assert result.returncode == (-signal.SIGKILL if hasattr(signal, "SIGKILL") else 73)


# 函数用途: 让一条到期正文损坏，另一条写冷详情后分别在换头前后中断，重启核对不丢不重。
def _interrupted_archive(service, now, size):
    path = service.path
    broken = _finished(candidate(size + 1), now - timedelta(days=42))
    healthy = _finished(candidate(size + 2), now - timedelta(days=41))
    with service._locked_candidates():
        rows = service._load_unlocked()
        rows.extend((broken, healthy))
        candidates._write_candidates_unlocked(path, rows, admission=candidates._NullAdmission())
    rows = CandidateRows(path, read_manifest(path))
    record = rows.index.get(rows.root, "row/" + broken.candidate_id)["record"]
    leaf = candidate_records_directory(path) / record["ref"]
    original = leaf.read_bytes()
    leaf.write_bytes(b"broken")
    header = path.read_bytes()

    _stop_at_head(path, now, "before")
    assert path.read_bytes() == header and leaf.read_bytes() == b"broken"
    month = path.parent / "candidates_archive" / (healthy.updated_at[:7] + ".jsonl")
    published = month.read_bytes()
    assert sum(json.loads(line)["candidate_id"] == healthy.candidate_id for line in published.splitlines()) == 1
    _stop_at_head(path, now, "after")
    assert path.read_bytes() != header and leaf.read_bytes() == b"broken"
    assert service.get(healthy.candidate_id).status_history == healthy.status_history
    assert month.read_bytes() == published
    _publish(leaf, original.decode())
    assert candidates.CandidateService(path).compact_terminal_candidates(now=now) == 1
    assert service.get(broken.candidate_id).status_history == broken.status_history
    assert candidates.CandidateService(path).compact_terminal_candidates(now=now) == 0


# 函数用途: 损坏派生页不能挡住新候选写入，尚未重建完的旧位置也不能让新到期项排到最后。
def _rebuild_damaged_page(service, now, size):
    path = service.path
    rows = CandidateRows(path, read_manifest(path))
    ref = candidates._TerminalIndex.load(rows).hot
    page = candidate_record_path(candidate_records_directory(path), ref["ref"]["ref"])
    page.write_bytes(b"broken page")
    assert len(set(candidates._candidate_body_family(rows.index, rows.root))) == size + 2
    with service._locked_candidates():
        rows = service._load_unlocked()
        target = _finished(candidate(size + 3), now - timedelta(days=45))
        rows.append(target)
        candidates._write_candidates_unlocked(path, rows, admission=candidates._NullAdmission())
    assert candidates.CandidateService(path).compact_terminal_candidates(now=now) == 1
    assert service.readonly_get(target.candidate_id).cold_detail_ref
    assert candidates.CandidateService(path).compact_terminal_candidates(now=now) == 0
    assert page.read_bytes() == b"broken page"
    assert service.readonly_page(limit=1).total == size + 3


# 函数用途: 让跨文件事务直接生成已维护的账本，核对重启开销，再验证异常退出和派生页损坏。
@pytest.mark.parametrize("owner", ("owners/local/main", "owners/providers/feishu/users/ou_synthetic"))
def test_terminal_transaction_recovery(tmp_path, owner):
    now = datetime(2026, 12, 20, 6, tzinfo=timezone.utc)
    idle, ledgers = [], {}
    for size in (200, 2000):
        path = tmp_path / str(size) / owner / "memory/candidates.jsonl"
        ledgers[size] = candidates.CandidateService(path)
        changes = candidates.candidate_incremental_plan(path, [_finished(candidate(i), now) for i in range(size)])
        head = changes.pop(path)
        for target, content in changes.items():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
        _publish(path, head)
        with _file_calls() as calls:
            assert candidates.CandidateService(path).compact_terminal_candidates(now=now) == 0
        idle.append(len(calls))
    print(f"{owner} 跨文件提交后重启 {idle}")
    assert idle[1] <= idle[0] + 12 and idle[1] < 100
    for size, service in ledgers.items():
        _interrupted_archive(service, now, size)
        _rebuild_damaged_page(service, now, size)


# 函数用途: 验证重启后空转、只改一条、旧版同位置改写、冷却到期和冷归档回读。
@pytest.mark.parametrize("owner", ("owners/local/main", "owners/providers/feishu/users/ou_synthetic"))
def test_terminal_work_tracks_changes(tmp_path, owner):
    now = datetime(2026, 12, 20, 6, tzinfo=timezone.utc)
    idle, changed, body_reads, changed_reads, ledgers = [], [], [], [], {}
    for size in (200, 2000):
        path = tmp_path / str(size) / owner / "memory/candidates.jsonl"
        service = candidates.CandidateService(path)
        rows = CandidateRows(path, {"root": None, "count": 0})
        for i in range(size):
            rows.append(_finished(candidate(i), now))
        _publish_old_plan(rows)
        del rows
        _take_over(path, size, now)
        with _file_calls() as calls:
            assert candidates.CandidateService(path).compact_terminal_candidates(now=now) == 0
        idle.append(len(calls))
        body_reads.append(sum(name.endswith(".row") for _, name in calls))
        ledgers[size] = service
    print(f"{owner} 候选重启后 {idle}，正文打开 {body_reads}")
    assert idle[1] <= idle[0] + 12 and idle[1] < 100
    assert body_reads == [0, 0]
    for size, service in ledgers.items():
        path = service.path
        early = now - timedelta(days=35)
        with service._locked_candidates():
            rows = service._load_unlocked()
            target = _finished(candidate(size), early)
            rows.append(target)
            candidates._write_candidates_unlocked(path, rows, admission=candidates._NullAdmission())
        with _file_calls() as calls:
            assert candidates.CandidateService(path).compact_terminal_candidates(now=now) == 1
        changed.append(len(calls))
        changed_reads.append(sum(name.endswith(".row") for _, name in calls))
        assert service.get(target.candidate_id).status_history == target.status_history
        assert service.compact_terminal_candidates(now=now + timedelta(days=1), max_hot_terminal=size - 1) == 0
        assert service.compact_terminal_candidates(now=now + timedelta(days=2), max_hot_terminal=size - 1) == 1
        legacy = CandidateRows(path, read_manifest(path))
        position = 1 if legacy[0].cold_detail_ref else 0
        other = replace(legacy[position], updated_at=early.isoformat())
        legacy[position] = other
        _publish_old_plan(legacy)
        assert candidates.CandidateService(path).compact_terminal_candidates(now=now) == 1
        assert service.readonly_get(other.candidate_id).cold_detail_ref
    print(f"{owner} 新增一条到期 {changed}，含读写探测的正文打开 {changed_reads}")
    assert changed[1] <= changed[0] + 100 and changed[1] < 500
    assert changed_reads[0] == changed_reads[1] <= 4
