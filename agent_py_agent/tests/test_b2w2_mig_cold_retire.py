"""B2-RUNTIME-02 part 2 (user Decision 1): orchestrator-owned retirement of sealed runtime archive segments (wave 2, mig)."""
from __future__ import annotations

import collections
import errno
import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
from agent_py_agent.agent.runtime_db.runtime_archive import runtime_archive_sealed_coverage
from agent_py_agent.agent.user_space import storage_migration as sm

_T0 = 1_796_000_000.0
_DAY = 86400.0
_BUDGET = {"max_rows": 64, "max_bytes": 32 * 1024, "slice_seconds": 30.0, "cpu_budget": 1.0}


@pytest.fixture(autouse=True)
def _fresh_process_state(monkeypatch):
    for name, value in (("_STARTED", set()), ("_SOURCE_SIGNATURES", {}), ("_PAUSED", {}), ("_QUIET", {}),
                        ("_MANIFEST_CACHE", {}), ("_CAUGHT_UP", {}), ("_FOREGROUND", {"active": 0, "arrivals": 0}),
                        ("_OWNER_FACTS", collections.OrderedDict()), ("_RESUME", {})):
        monkeypatch.setattr(sm, name, value, raising=False)


# 函数用途: 模拟进程重启：清空编排器的进程内状态。
def _restart():
    for name in ("_STARTED", "_SOURCE_SIGNATURES", "_PAUSED", "_QUIET", "_MANIFEST_CACHE", "_CAUGHT_UP", "_OWNER_FACTS",
                 "_RESUME"):
        getattr(sm, name, set()).clear()


# 函数用途: 建一个 owner：真实运行库（run -> task_run -> task 身份链完整）里 200 条已结算的旧操作、一份审计热源与留存策略。
def _owner(root: Path, **policy) -> Path:
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository

    root.mkdir(parents=True)
    (root / "retention.json").write_text(json.dumps({**MemoryRetentionPolicy().to_dict(), **policy}), encoding="utf-8")
    RuntimeRepository(root / "runtime.db")
    conn = sqlite3.connect(root / "runtime.db")
    task = {row[1]: "" for row in conn.execute("PRAGMA table_info(tasks)") if row[3] and row[4] is None}
    task.update(task_id="task", owner_id="owner", thread_id="")
    conn.execute(f"INSERT INTO tasks({','.join(task)}) VALUES({','.join('?' * len(task))})", tuple(task.values()))
    conn.execute("INSERT INTO task_runs(task_run_id,task_id,status,created_at,updated_at) VALUES('tr','task','done',1,2)")
    conn.execute("INSERT INTO agent_runs(agent_run_id,task_run_id,status,current_attempt_id,created_at,updated_at)"
                 " VALUES('run','tr','done','attempt-run',1,2)")
    start = _T0 - 400 * _DAY
    conn.executemany(
        "INSERT INTO tool_operations(operation_id,agent_run_id,attempt_id,attempt_generation,tool_operation_generation,"
        "operation_type,canonical_scope,status,handler_started_at,settled_at,outcome_json,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ((f"op-{i:04d}", "run", "attempt-run", 1, i, "shell", "", "SUCCEEDED", start + i * 3 * _DAY, start + i * 3 * _DAY,
          json.dumps({"result": {"ok": True, "output": "o" * 300}}), start + i * 3 * _DAY, start + i * 3 * _DAY + 1)
         for i in range(1, 41)))
    conn.commit()
    conn.close()
    audit = root / "logs" / "audit" / "audit.jsonl"
    audit.parent.mkdir(parents=True)
    audit.write_text("".join(json.dumps({"entry_id": f"e{i}", "timestamp": start + i * _DAY}) + "\n" for i in range(30)))
    return root


# 函数用途: 在给定时刻推进若干片（足够跨月重新追平并进入空闲片）。
def _visit(root: Path, now: float, slices: int = 12) -> list[dict]:
    return [sm.run_storage_migration_slice(root, now=now, **_BUDGET) for _ in range(slices)]


# 函数用途: 在 T0 把 owner 全部封存到 verified，返回 (运行域段记录, 审计域段记录, 运行域覆盖)。
def _sealed(root: Path) -> tuple[list, list, tuple]:
    _visit(root, _T0, 40)
    manifest = sm.read_manifest(root)
    assert {manifest["domains"][domain]["state"] for domain in sm.DOMAIN_ORDER} == {"verified"}
    runtime, audit = (manifest["domains"][name]["sealed_segments"] for name in ("runtime", "audit"))
    assert len(runtime) >= 2 and all(item["sealed_at"] == _T0 for item in runtime)
    return runtime, audit, runtime_archive_sealed_coverage(root)


# 函数用途: oracle 式核验剩余的运行域段（owner 内、日期目录、普通文件、整文件摘要相符），返回其行身份集合。
def _verify_remaining(root: Path) -> set[str]:
    found = set()
    for item in sm.read_manifest(root)["domains"]["runtime"]["sealed_segments"]:
        path = root / item["relative_path"]
        assert path.is_file() and not path.is_symlink() and hashlib.sha256(path.read_bytes()).hexdigest() == item["sha256"]
        found.update(json.loads(line)["payload"]["operation_id"] for line in path.read_bytes().splitlines())
    return found


# LLM: 封存 179 天的段保留，181 天的段退役：清单先移出记录并记入紧凑摘要，文件与空月目录随后删除；其他域的段、
#   保留期覆盖（续点与待补表）都不变。
# 函数用途: 验证运行域冷段按 audit_days 退役且只动运行域段。
def test_segments_retire_after_audit_days_from_their_seal_time_and_nothing_else_changes(tmp_path):
    root = _owner(tmp_path / "owner")
    runtime, audit, coverage = _sealed(root)
    assert not any(receipt.get("retired") for receipt in _visit(root, _T0 + 179 * _DAY))
    assert sm.read_manifest(root)["domains"]["runtime"]["sealed_segments"] == runtime
    retired = sum(receipt.get("retired", 0) for receipt in _visit(root, _T0 + 181 * _DAY))
    manifest = sm.read_manifest(root)
    entry = manifest["domains"]["runtime"]
    assert retired == len(runtime) and entry["sealed_segments"] == []
    summary = entry["retired"]
    assert (summary["segments"], summary["rows"], summary["bytes"]) == (
        len(runtime), sum(item["rows"] for item in runtime), sum(item["bytes"] for item in runtime))
    assert summary["highwater"] == max(item["end_offset"] for item in runtime) and len(summary["digest"]) == 64
    assert not (root / "data/runtime/archive").exists() or not any((root / "data/runtime/archive").iterdir())
    assert manifest["domains"]["audit"]["sealed_segments"] == audit
    assert all((root / item["relative_path"]).is_file() for item in audit)
    assert runtime_archive_sealed_coverage(root) == coverage  # retention-lane coverage unchanged
    assert (entry["source_highwater"], entry["state"]) == (coverage[0], "verified")


# 函数用途: 验证 audit_days=0（永久保留）、整 owner legal hold 与读不出的策略都不退役。
@pytest.mark.parametrize("policy", [{"audit_days": 0}, {"legal_hold": True}, None])
def test_keep_forever_owner_hold_or_unreadable_policy_retires_nothing(tmp_path, policy):
    root = _owner(tmp_path / "owner", **(policy or {}))
    if policy is None:
        (root / "retention.json").write_text("{not json", encoding="utf-8")
    runtime, _audit, _coverage = _sealed(root)
    assert not any(receipt.get("retired") for receipt in _visit(root, _T0 + 3650 * _DAY))
    assert sm.read_manifest(root)["domains"]["runtime"]["sealed_segments"] == runtime
    assert all((root / item["relative_path"]).is_file() for item in runtime)


# LLM: 按任务的 legal hold：段里有被 hold 任务的行就保留整段；其余到期段照常退役，剩余段 oracle 式核验无误。
# 函数用途: 验证被 hold 任务所在的段保留，且之后的空闲片不再整份读清单、不再重读被 hold 的段。
def test_a_segment_holding_a_row_of_a_held_task_is_kept(tmp_path, monkeypatch):
    root = _owner(tmp_path / "owner")
    runtime, _audit, _coverage = _sealed(root)
    conn = sqlite3.connect(root / "runtime.db")  # one old operation now belongs to a held task's run
    conn.execute("INSERT INTO task_runs(task_run_id,task_id,status,created_at,updated_at) VALUES('tr2','task','done',1,2)")
    conn.commit()
    conn.close()
    held_path = runtime[0]["relative_path"]
    held_rows = {json.loads(line)["payload"]["operation_id"] for line in (root / held_path).read_bytes().splitlines()}
    policy = {**MemoryRetentionPolicy().to_dict(), "legal_hold_task_ids": ["task"]}
    (root / "retention.json").write_text(json.dumps(policy), encoding="utf-8")
    _visit(root, _T0 + 181 * _DAY)
    remaining = sm.read_manifest(root)["domains"]["runtime"]["sealed_segments"]
    assert remaining == runtime  # every row belongs to run -> tr -> task, which is held: nothing retires
    assert held_rows <= _verify_remaining(root)
    reads, scans, passes = [], [], []
    real_read, real_scan, real_pass = sm.read_manifest, sm._segment_touches_held, sm._retire_runtime_slice
    monkeypatch.setattr(sm, "read_manifest", lambda owner: (reads.append(owner), real_read(owner))[1])
    monkeypatch.setattr(sm, "_segment_touches_held", lambda *args: (scans.append(args[1]), real_scan(*args))[1])
    monkeypatch.setattr(sm, "_retire_runtime_slice", lambda *args: (passes.append(args[0]), real_pass(*args))[1])
    sm._MANIFEST_CACHE.clear()  # another owner took the one-entry catalog cache
    _visit(root, _T0 + 182 * _DAY)  # a later idle visit in the same month: the catalog is not read at all
    assert reads == [] and scans == [] and passes == []
    _restart()  # a new process: the next check time comes from the small checkpoint, not from a catalog pass
    _visit(root, _T0 + 182 * _DAY)
    assert reads == [] and scans == [] and passes == []
    for day in (200, 360):  # later months (each domain re-checks once a month); nothing new can expire before T0+361d
        sm._MANIFEST_CACHE.clear()
        _visit(root, _T0 + day * _DAY)
    assert scans == [] and passes == []  # the held segments are remembered: no retire pass, no segment re-read
    monkeypatch.setattr(sm, "read_manifest", real_read)
    policy["legal_hold_task_ids"] = ["another-task"]
    (root / "retention.json").write_text(json.dumps(policy), encoding="utf-8")
    _visit(root, _T0 + 181 * _DAY)
    assert sm.read_manifest(root)["domains"]["runtime"]["sealed_segments"] == []


# LLM: 78aee35b1 的段记录没有 sealed_at：按路径日期段与文件修改时间较晚者判定，旧月份目录不会让刚封存的段提前退役。
# 函数用途: 验证旧记录的封存时刻按较晚者推定、绝不提前退役。
def test_a_legacy_record_without_seal_time_is_judged_by_its_file_time_and_never_early(tmp_path):
    root = _owner(tmp_path / "owner")
    runtime, _audit, _coverage = _sealed(root)

    def legacy(data):
        for item in data["domains"]["runtime"]["sealed_segments"]:
            item.pop("sealed_at")
    sm.update_manifest(root, legacy)
    for item in runtime:  # the files were written at T0 although their period directories are a year older
        os.utime(root / item["relative_path"], (_T0, _T0))
    _restart()
    assert not any(receipt.get("retired") for receipt in _visit(root, _T0 + 179 * _DAY))
    assert len(sm.read_manifest(root)["domains"]["runtime"]["sealed_segments"]) == len(runtime)
    assert sum(receipt.get("retired", 0) for receipt in _visit(root, _T0 + 181 * _DAY)) == len(runtime)


# LLM: Astra-1 P1（5d54aee）：旧记录的封存时刻要取文件修改时间；这次观测一次读不出（EIO）时旧代码退回路径期间结束（一年多以前），
#   把一天前才封存的段提前 179 天退役。现在本轮保留该段与记录、回执报告可恢复错误码，其余段照常独立判定；恢复后仍保留（才一天），
#   满 180 天照常退役。
# 函数用途: 验证旧记录封存时刻观测失败时保留并报告，恢复后按真实封存时刻退役。
def test_an_unavailable_legacy_seal_time_keeps_the_segment_and_reports_a_recoverable_code(tmp_path, monkeypatch):
    root = _owner(tmp_path / "owner")
    runtime, _audit, coverage = _sealed(root)

    def legacy(data):
        for item in data["domains"]["runtime"]["sealed_segments"]:
            item.pop("sealed_at")
    sm.update_manifest(root, legacy)
    for item in runtime:  # sealed at T0, although their event periods are over a year older
        os.utime(root / item["relative_path"], (_T0, _T0))
    _restart()
    target = root / runtime[0]["relative_path"]
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    real_lstat, faults = os.lstat, []

    def observe(path, *args, **kwargs):
        if not faults and Path(path) == target and sys._getframe(1).f_code.co_name == "_seal_time":
            faults.append(path)
            raise OSError(errno.EIO, "one synthetic metadata read failure")
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(sm.os, "lstat", observe)
    receipts = _visit(root, _T0 + _DAY)  # one failed observation at day 1, then the next runtime visit recovers
    assert faults and "STORAGE_MIGRATION_SEAL_TIME_UNAVAILABLE" in [receipt.get("error") for receipt in receipts]
    assert sm.read_manifest(root)["domains"]["runtime"]["sealed_segments"] == [
        {key: value for key, value in item.items() if key != "sealed_at"} for item in runtime]
    assert target.is_file() and hashlib.sha256(target.read_bytes()).hexdigest() == digest
    receipts = _visit(root, _T0 + _DAY)
    assert not any(receipt.get("retired") or receipt.get("error") for receipt in receipts)
    assert len(sm.read_manifest(root)["domains"]["runtime"]["sealed_segments"]) == len(runtime)
    assert sum(receipt.get("retired", 0) for receipt in _visit(root, _T0 + 181 * _DAY)) == len(runtime)
    assert runtime_archive_sealed_coverage(root) == coverage


# 函数用途: 验证段目录列着、磁盘上却不在的段不退役（记录保留、回执报告完整性错误码），其余到期段照常退役。
def test_a_listed_segment_missing_on_disk_is_reported_and_not_retired(tmp_path):
    root = _owner(tmp_path / "owner")
    runtime, _audit, _coverage = _sealed(root)
    (root / runtime[0]["relative_path"]).unlink()
    receipts = _visit(root, _T0 + 181 * _DAY)
    listed = sm.read_manifest(root)["domains"]["runtime"]["sealed_segments"]
    assert listed == runtime[:1] and sum(receipt.get("retired", 0) for receipt in receipts) == len(runtime) - 1
    assert "STORAGE_MIGRATION_SEGMENT_MISSING" in [receipt.get("error") for receipt in receipts]


class _Crash(BaseException):
    """A process kill between the manifest publish and the unlink."""


# LLM: 清单已发布、文件尚未删除时进程被杀：重启后的第一片按检查点里的待删意图删掉文件，摘要不重复计数，覆盖不变。
# 函数用途: 验证退役在清单发布与删文件之间崩溃后幂等收尾。
def test_a_kill_between_the_manifest_publish_and_the_unlink_is_idempotent(tmp_path, monkeypatch):
    root = _owner(tmp_path / "owner")
    runtime, _audit, coverage = _sealed(root)
    real_unlink = sm._unlink_paths
    armed = {"left": 1}

    def unlink(owner_root, paths):
        if armed["left"] and paths and all(path.startswith("data/runtime/archive/") for path in paths):
            armed["left"] = 0
            raise _Crash
        return real_unlink(owner_root, paths)

    monkeypatch.setattr(sm, "_unlink_paths", unlink)
    with pytest.raises(_Crash):
        _visit(root, _T0 + 181 * _DAY)
    entry = sm.read_manifest(root)["domains"]["runtime"]
    gone = [item for item in runtime if item not in entry["sealed_segments"]]
    assert gone and all((root / item["relative_path"]).is_file() for item in gone)  # published, not yet unlinked
    _restart()
    _visit(root, _T0 + 181 * _DAY)
    entry = sm.read_manifest(root)["domains"]["runtime"]
    assert entry["sealed_segments"] == [] and entry["retired"]["segments"] == len(runtime)
    assert not any((root / item["relative_path"]).exists() for item in runtime)
    assert runtime_archive_sealed_coverage(root) == coverage
    assert json.loads(sm.checkpoint_path(root).read_text()).get("unlink") == []
