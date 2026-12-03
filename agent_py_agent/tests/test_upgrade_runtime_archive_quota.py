"""有限配额下的原位升级、未发布游标和仅存冷副本，均使用真实文件与运行库。"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.runtime_db import history_retention
from agent_py_agent.agent.runtime_db.runtime_archive import (
    advance_runtime_archive_slice,
    runtime_archive_generation,
)
from agent_py_agent.agent.user_space import storage_migration
from agent_py_agent.agent.user_space.owner_quota import (
    OwnerQuotaChange,
    OwnerQuotaExceeded,
    OwnerQuotaLockContention,
    RetainedCopyHeadroom,
    owner_logical_usage_bytes,
    owner_quota_enforcer_from_policy,
)
from agent_py_agent.agent.user_space.storage_lanes import StorageLaneBudget, StorageLaneRequest
from agent_py_agent.tests.test_b2_lead_storage_migration import (
    _RUNTIME_NOW,
    _add_operations,
    _runtime_owner,
)

MIB = 1024**2


def _gate(root, mb=16, config=None):
    (root / "quota.json").write_text(json.dumps({"schema_version": "quota.v2", "max_disk_mb": mb}), encoding="utf-8")
    return owner_quota_enforcer_from_policy(root, config=config)


def _direct(root, state):
    return advance_runtime_archive_slice(root, state=state, max_rows=32, max_bytes=MIB,
                                         deadline=time.monotonic() + 5, should_yield=lambda: False)


def _run(root):
    return storage_migration.run_storage_migration_slice(root, max_rows=2, max_bytes=MIB,
                                                        slice_seconds=1, cpu_budget=1, now=_RUNTIME_NOW)


def test_retained_copy_budget_uses_real_staging_and_leaves_the_business_gate_intact(tmp_path):
    # 自定义已有临界水位，低于硬上限但不足以同时容纳暂存块和最终段。
    gate = _gate(tmp_path, 8, SimpleNamespace(owner_quota_pressure_high_percent=40,
                                              owner_quota_pressure_critical_percent=50))
    target = tmp_path / "payload"
    with target.open("wb") as output:
        output.truncate(3 * MIB)
    copy = tmp_path / "verified-copy"
    with gate.admission() as admission, pytest.raises(RetainedCopyHeadroom) as denied:
        admission.check([OwnerQuotaChange(copy, MIB // 2)], staging_bytes=2 * MIB, retained_copy=True)
    assert denied.value.ceiling_bytes == 4 * MIB and denied.value.projection.max_bytes == 8 * MIB
    assert not copy.exists()
    with gate.reserve([OwnerQuotaChange(target, 4096, append=True)]), target.open("ab") as output:
        output.write(b"x" * 4096)
    with pytest.raises(OwnerQuotaExceeded) as ordinary, gate.reserve([OwnerQuotaChange(target, 8 * MIB, append=True)]):
        pytest.fail("超额写入已进入文件主体")
    assert type(ordinary.value) is OwnerQuotaExceeded and target.stat().st_size == 3 * MIB + 4096


def test_quota_contention_releases_sqlite_and_preserves_multi_month_pending_rows(tmp_path):
    home, conn = _runtime_owner(tmp_path, rows=2, stuck=1)
    root = home.owner_home_dir
    with closing(conn):
        _add_operations(conn, 3, 1, created=_RUNTIME_NOW, output_bytes=16_000)
        state = {"source_generation": runtime_archive_generation(root), "source_highwater": 1,
                 "snapshot_end": 3, "domain_state": {"pending_rowids": [1]}}
        conn.execute("UPDATE tool_operations SET status='SUCCEEDED', settled_at=100 WHERE rowid=1")
        conn.commit()
        with ThreadPoolExecutor(1) as pool:
            with _gate(root).admission():
                denied = pool.submit(_direct, root, state).result(timeout=5)
            assert denied["deferred"] == {"reason": "owner_quota_busy", "effect_outcome": "not_started"}
            assert denied["source_highwater"] == 1 and denied["domain_state"] == {"pending_rowids": [1]}
            assert not denied["complete"] and not denied["new_segments"] and not (root / "data/runtime/archive").exists()
            # 前片结束后，独立连接可以取得独占写事务；续跑中两个不同月份一并封存。
            conn.execute("BEGIN EXCLUSIVE")
            conn.rollback()
            sealed = pool.submit(_direct, root, denied).result(timeout=5)
        assert sealed["complete"] and sealed["source_highwater"] == 3
        assert sealed["domain_state"] == {"pending_rowids": []} and len(sealed["new_segments"]) == 2
        ids = [json.loads(line)["source_offset"] for item in sealed["new_segments"]
               for line in (root / item["relative_path"]).read_bytes().splitlines()]
        assert sorted(ids) == [1, 2, 3]


def test_foreground_cannot_spend_the_same_reservation_during_segment_adoption(tmp_path, monkeypatch):
    home, conn = _runtime_owner(tmp_path, rows=8)
    root = home.owner_home_dir
    gate = _gate(root)
    stage_part = storage_migration._stage_part
    observed = []

    def foreground():
        with gate.admission(blocking=False):
            pass

    with closing(conn), ThreadPoolExecutor(1) as pool:
        def observe(root, opened, part):
            with pytest.raises(OwnerQuotaLockContention):
                pool.submit(foreground).result(timeout=5)
            observed.append(bool(opened))
            return stage_part(root, opened, part)

        monkeypatch.setattr(storage_migration, "_stage_part", observe)
        for _ in range(24):
            _run(root)
        assert False in observed and True in observed
        pool.submit(foreground).result(timeout=5)


def test_crash_after_raw_write_cleans_unpublished_copy_before_quota_retry(tmp_path):
    home, conn = _runtime_owner(tmp_path, rows=8)
    root = home.owner_home_dir
    conn.close()
    gate = _gate(root)
    child = """
import os
import sys
from pathlib import Path
from agent_py_agent.agent.user_space import storage_migration as migration
root = Path(sys.argv[1])
migration._stage_part = lambda *args: os._exit(42)
for _ in range(8):
    migration.run_storage_migration_slice(root, max_rows=3, max_bytes=1 << 20, slice_seconds=1, cpu_budget=1)
"""
    child_result = subprocess.run([sys.executable, "-B", "-c", child, str(root)], timeout=20, check=False)
    assert child_result.returncode == 42
    archive = root / "data/runtime/archive"
    raw, = archive.glob("*/*.jsonl")
    assert raw.relative_to(root).as_posix() in {
        item["path"] for item in json.loads(storage_migration.checkpoint_path(root).read_bytes())["unlink"]}
    padding = root / "business-padding"
    with padding.open("wb") as output:
        output.truncate(gate.max_bytes - owner_logical_usage_bytes(root, exact=True) - 128 * 1024)
    attempts = [_run(root) for _ in range(8)]
    assert any(r.get("reason") == "retained_copy_headroom" for r in attempts)
    assert not list(archive.glob("*/*.jsonl"))
    with gate.reserve([OwnerQuotaChange(padding, 0)]), padding.open("wb"):
        pass
    for _ in range(24):
        _run(root)
    entry = storage_migration.read_manifest(root)["domains"]["runtime"]
    ids = [json.loads(line)["source_offset"] for item in entry["sealed_segments"]
           for line in (root / item["relative_path"]).read_bytes().splitlines()]
    assert entry["state"] == "verified" and sorted(ids) == list(range(1, 9))
    assert {p.relative_to(root).as_posix() for p in archive.glob("*/*.jsonl")} == {
        item["relative_path"] for item in entry["sealed_segments"]}


def test_near_limit_resume_then_charge_verified_cold_only_rows(tmp_path):
    home, conn = _runtime_owner(tmp_path, rows=8)
    root = home.owner_home_dir
    gate = _gate(root)
    padding = root / "business-padding"
    with closing(conn):
        original = dict(conn.execute("SELECT operation_id,outcome_json FROM tool_operations"))
        with padding.open("wb") as output:
            output.truncate(gate.max_bytes - owner_logical_usage_bytes(root, exact=True) - 128 * 1024)
        observed = [_run(root) for _ in range(12)]
        deferred = [r for r in observed if r.get("reason") == "retained_copy_headroom"]
        assert len(deferred) >= 2 and all(r["source_highwater"] == 0 and r["snapshot_end"] == 8
                                         and r["effect_outcome"] == "not_started" and r["rows"] == 0 for r in deferred)
        assert not (root / "data/runtime/archive").exists()
        request = StorageLaneRequest("runtime_history", home, _RUNTIME_NOW, {}, StorageLaneBudget(None, None, None),
                                     False, False, None, None, config=SimpleNamespace(storage_migration_cpu_budget_percent=25))
        for _ in range(8):
            history_retention.maintain_runtime_history_lane(request)
        assert dict(conn.execute("SELECT operation_id,outcome_json FROM tool_operations")) == original
        with gate.reserve([OwnerQuotaChange(padding, 0)]), padding.open("wb"):
            pass
        for _ in range(40):
            _run(root)
            entry = storage_migration.read_manifest(root)["domains"].get("runtime", {})
            if entry.get("state") == "verified":
                break
        assert entry["source_highwater"] == entry["snapshot_end"] == len(original)
        records = {}
        for seg in entry["sealed_segments"]:
            raw = (root / seg["relative_path"]).read_bytes()
            assert hashlib.sha256(raw).hexdigest() == seg["sha256"]
            for line in raw.splitlines():
                row = json.loads(line)["payload"]
                assert row["operation_id"] not in records
                records[row["operation_id"]] = row["outcome_json"]
        assert records == original
        for _ in range(16):
            history_retention.maintain_runtime_history_lane(request)
        hot = dict(conn.execute("SELECT operation_id,outcome_json FROM tool_operations"))
        assert original.keys() - hot.keys() and all(original[k] == v for k, v in hot.items())
        # 仅在测试副本中移出一个实段再放回，测量精确计费差额，同时验证同目录普通文件也计费。
        segment = root / entry["sealed_segments"][0]["relative_path"]
        relocated = tmp_path / "measurement"
        billed = owner_logical_usage_bytes(root, exact=True)
        segment.rename(relocated)
        try:
            assert billed - owner_logical_usage_bytes(root, exact=True) == relocated.stat().st_size
        finally:
            relocated.rename(segment)
        (segment.parent / "ordinary-user-data").write_bytes(b"x" * 4096)
        assert owner_logical_usage_bytes(root, exact=True) == billed + 4096
