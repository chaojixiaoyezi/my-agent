"""Contract C3 / P1-03-ARCHIVE：冷段可用性校验与热行清理安全门行为回归测试。

覆盖：
1. ~110 MiB 真实 SQLite 布局、30/180 天窗口下的健康段清理、单段缺失保留、单段截短保留及修复后重试恢复。
2. 每轮校验全部 1,536 个目标操作均至少有一份可完整读回的正文（核对 SHA-256 摘要与真实字段）。
3. 外置正文（tool_operation_result_blobs）引用与文件保留、提交前并发撤段复核、写锁外校验（零写锁内全文件哈希）。
4. 区分策略正式退役的段与意外缺失的在役段、audit_days=0 永久冷保留、同代补封不重叠边界、重建后连续性、legal hold 与表尾保护。
5. 有界工作量测量（按批/预算核对、复用不可变段证据不重复全量读盘）。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import time
from collections import Counter
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
from agent_py_agent.agent.runtime_db import history_retention as retention
from agent_py_agent.agent.runtime_db import runtime_archive as archive
from agent_py_agent.agent.runtime_db import tool_result_blobs as blobs
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.user_space import storage_migration as sm
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.storage_lanes import (
    StorageLaneBudget,
    StorageLaneRequest,
    validate_lane_receipt,
)

DAY = 86400.0


@pytest.fixture(autouse=True)
def _reset_archive_cache_and_migration_state(monkeypatch):
    with archive._SEGMENT_CACHE_LOCK:
        archive._SEGMENT_PROOF_CACHE.clear()
        archive._SEGMENT_CACHE_MEMBERS = 0
    for name, value in (
        ("_STARTED", set()), ("_SOURCE_SIGNATURES", {}), ("_PAUSED", {}), ("_QUIET", {}),
        ("_MANIFEST_CACHE", {}), ("_CAUGHT_UP", {}), ("_FOREGROUND", {"active": 0, "arrivals": 0}),
    ):
        monkeypatch.setattr(sm, name, value, raising=False)


def _seed_owner(root: Path, *, rows: int = 0, policy: MemoryRetentionPolicy | None = None):
    home = home_paths(root)
    home.owner_home_dir.mkdir(parents=True, exist_ok=True)
    home.owner_retention_json.write_text(
        json.dumps((policy or MemoryRetentionPolicy()).to_dict()), encoding="utf-8",
    )
    RuntimeRepository(home.owner_home_dir / "runtime.db")
    conn = sqlite3.connect(home.owner_home_dir / "runtime.db")
    task_columns = {row[1]: "" for row in conn.execute("PRAGMA table_info(tasks)") if row[3] and row[4] is None}
    task_columns.update(task_id="task", owner_id=home.owner_id, thread_id="")
    conn.execute(f"INSERT INTO tasks({','.join(task_columns)}) VALUES({','.join('?' * len(task_columns))})",
                 tuple(task_columns.values()))
    conn.execute("INSERT INTO task_runs(task_run_id,task_id,status,created_at,updated_at) VALUES('tr','task','done',1,2)")
    conn.execute("INSERT INTO agent_runs(agent_run_id,task_run_id,status,current_attempt_id,created_at,updated_at) "
                 "VALUES('run','tr','done','attempt-run',1,2)")
    conn.execute("INSERT INTO agent_attempts(attempt_id,agent_run_id,attempt_generation,status,started_at,ended_at) "
                 "VALUES('attempt-run','run',1,'done',1,2)")
    if rows:
        created = time.time() - 40 * DAY
        conn.executemany(
            "INSERT INTO tool_operations(operation_id,agent_run_id,attempt_id,attempt_generation,"
            "tool_operation_generation,operation_type,canonical_scope,status,handler_started_at,settled_at,"
            "outcome_json,created_at,updated_at) VALUES(?,'run','attempt-run',1,?,'audit_fixture','','SUCCEEDED',?,?,?,?,?)",
            ((f"op-{idx:05d}", idx + 1, created + idx, created + idx + 1,
              json.dumps({"schema": "managed_operation.v1", "args_hash": f"h-{idx}", "result": {
                  "ok": True, "tool": "audit_fixture", "output": f"body-{idx}-" + ("x" * 2048),
                  "effect_source_ref": f"test://op-{idx}", "effect_outcome": "confirmed"}}),
              created + idx, created + idx + 2) for idx in range(rows)),
        )
    conn.commit()
    return home, conn


def _seal_all(root: Path, *, now: float, expected_highwater: int, config: AgentConfig | None = None) -> dict:
    budget = sm.storage_migration_slice_budget(config or AgentConfig())
    for _ in range(2400):
        sm.run_storage_migration_slice(root, now=now, **budget)
        runtime = sm.read_manifest(root)["domains"].get("runtime", {})
        if runtime.get("source_highwater") == expected_highwater and runtime.get("state") == "verified":
            return runtime
    raise AssertionError("runtime domain did not reach verified")


def _drain_lane(home, *, now: float, config: AgentConfig | None = None, max_turns: int = 80,
                budget: StorageLaneBudget | None = None, commit=None,
                stop_when_fault_settled: bool = False) -> list[dict]:
    receipts = []
    settled_passes = 0
    for _ in range(max_turns):
        receipt = retention.maintain_runtime_history_lane(StorageLaneRequest(
            "runtime_history", home, now, {}, budget or StorageLaneBudget(None, None, None),
            False, False, None, commit, config=config or AgentConfig(),
        ))
        validate_lane_receipt(receipt)
        receipts.append(receipt)
        if receipt["complete"]:
            break
        if (stop_when_fault_settled and receipt.get("errors")
                and receipt.get("cursor", {}).get("tool_operations_retire") == 0
                and receipt.get("retired_tool_operations") == 0):
            settled_passes += 1
            if settled_passes >= 2:
                break
    return receipts


def _read_verified_cold_bodies(owner_root: Path, manifest_domain: dict, *,
                               skip_paths: set[str] | None = None) -> dict[str, dict]:
    """独立核对所有在盘冷档段文件 SHA-256、字节数与行数，返回可读操作记录映射。"""
    bodies: dict[str, dict] = {}
    for seg in manifest_domain.get("sealed_segments", []):
        if skip_paths and seg["relative_path"] in skip_paths:
            continue
        path = owner_root / seg["relative_path"]
        if not path.is_file():
            continue
        raw = path.read_bytes()
        assert hashlib.sha256(raw).hexdigest() == seg["sha256"]
        assert len(raw) == seg["bytes"]
        lines = raw.splitlines()
        assert len(lines) == seg["rows"]
        for line in lines:
            record = json.loads(line)
            payload = record["payload"]
            bodies[payload["operation_id"]] = payload
    return bodies


def _read_hot_bodies(conn) -> dict[str, dict]:
    conn.row_factory = sqlite3.Row
    try:
        return {
            row["operation_id"]: dict(row)
            for row in conn.execute(f"SELECT {','.join(archive._COLUMNS)} FROM tool_operations")
        }
    finally:
        conn.row_factory = None


def _assert_all_bodies_intact(conn, owner_root: Path, expected_payloads: dict[str, dict], *,
                              skip_cold_paths: set[str] | None = None) -> tuple[dict, dict]:
    manifest_runtime = sm.read_manifest(owner_root)["domains"]["runtime"]
    hot = _read_hot_bodies(conn)
    cold = _read_verified_cold_bodies(owner_root, manifest_runtime, skip_paths=skip_cold_paths)
    assert set(expected_payloads) <= (set(hot) | set(cold))
    for op_id, expected in expected_payloads.items():
        if op_id in hot:
            assert hot[op_id]["outcome_json"] == expected["outcome_json"]
            assert hot[op_id]["status"] == expected["status"]
        else:
            assert cold[op_id]["outcome_json"] == expected["outcome_json"]
            assert cold[op_id]["status"] == expected["status"]
    return hot, cold


@pytest.fixture(scope="module")
def large_archive_template(tmp_path_factory):
    """构造一次 ~110 MiB (114.8 MB)、1,536 行、40 天前结算、14 个已验证冷段的权威模板。"""
    root_dir = tmp_path_factory.mktemp("large_archive_110mib")
    home, conn = _seed_owner(root_dir / "template")
    owner_root = Path(home.owner_home_dir)
    config = AgentConfig()
    now = 1_796_240_000.0
    created = now - 40 * DAY
    counts = 1536
    conn.executemany(
        "INSERT INTO tool_operations(operation_id,agent_run_id,attempt_id,attempt_generation,"
        "tool_operation_generation,operation_type,canonical_scope,status,handler_started_at,settled_at,"
        "outcome_json,created_at,updated_at) "
        "VALUES(?,'run','attempt-run',1,?,'audit_fixture','','SUCCEEDED',?,?,?,?,?)",
        ((f"arc-{idx:05d}", idx + 1, created + idx, created + idx + 1,
          json.dumps({"schema": "managed_operation.v1", "args_hash": f"arc-{idx:05d}", "result": {
              "ok": True, "tool": "audit_fixture",
              "output": f"unique-return-arc-{idx:05d}-" + ("x" * 73728),
              "effect_source_ref": f"test://arc-{idx:05d}", "effect_outcome": "confirmed"}}),
          created + idx, created + idx + 2) for idx in range(counts)),
    )
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    db_bytes = (owner_root / "runtime.db").stat().st_size
    assert db_bytes > 100 * 1024 * 1024
    runtime = _seal_all(owner_root, now=now, expected_highwater=counts, config=config)
    assert len(runtime["sealed_segments"]) == 14
    expected_payloads = _read_hot_bodies(conn)
    conn.close()
    return {
        "template_dir": root_dir / "template",
        "now": now,
        "db_bytes": db_bytes,
        "counts": counts,
        "expected_payloads": expected_payloads,
    }


def _clone_large_owner(tmp_path: Path, template: dict):
    case_dir = tmp_path / "case"
    shutil.copytree(template["template_dir"], case_dir)
    home = home_paths(case_dir)
    owner_root = Path(home.owner_home_dir)
    new_gen = archive.runtime_archive_generation(owner_root)

    def rebind(data: dict) -> None:
        entry = data["domains"]["runtime"]
        entry["source_generation"] = new_gen
        for seg in entry.get("sealed_segments", []):
            seg["source_generation"] = new_gen

    sm.update_manifest(owner_root, rebind)
    conn = sqlite3.connect(owner_root / "runtime.db")
    return home, owner_root, conn


def test_110mib_healthy_segments_retire_and_verify_each_segment_once(tmp_path, large_archive_template, monkeypatch):
    home, owner_root, conn = _clone_large_owner(tmp_path, large_archive_template)
    try:
        verify_calls: list[str] = []
        real_verify = sm.verify_segment

        def spy_verify(root, segment, **kwargs):
            verify_calls.append(str(segment.get("relative_path")))
            return real_verify(root, segment, **kwargs)

        monkeypatch.setattr(sm, "verify_segment", spy_verify)

        in_write_gate = {"active": False}
        reads_in_write_gate: list[str] = []

        def tracked_commit(op):
            in_write_gate["active"] = True
            try:
                return op()
            finally:
                in_write_gate["active"] = False

        def spy_verify_gate(root, segment, **kwargs):
            if in_write_gate["active"]:
                reads_in_write_gate.append(str(segment.get("relative_path")))
            verify_calls.append(str(segment.get("relative_path")))
            return real_verify(root, segment, **kwargs)

        monkeypatch.setattr(sm, "verify_segment", spy_verify_gate)

        receipts = _drain_lane(home, now=large_archive_template["now"], commit=tracked_commit)
        assert receipts[-1]["complete"] is True
        assert "errors" not in receipts[-1]
        assert sum(r["retired_tool_operations"] for r in receipts) == 1535
        # 14 个冷段每个至多完整读盘核验 1 次（绝不按行或按批重复全量哈希）；写门内零段读盘/哈希。
        assert len(verify_calls) == 14 and len(set(verify_calls)) == 14
        assert reads_in_write_gate == []

        hot, cold = _assert_all_bodies_intact(conn, owner_root, large_archive_template["expected_payloads"])
        assert sorted(hot) == ["arc-01535"]
        assert len(cold) == 1536
        assert conn.execute("SELECT COUNT(*) FROM tool_operation_tombstones").fetchone()[0] == 1535
    finally:
        conn.close()


def test_110mib_missing_segment_retains_hot_rows_reports_scope_and_keeps_all_readable(
    tmp_path, large_archive_template,
):
    home, owner_root, conn = _clone_large_owner(tmp_path, large_archive_template)
    try:
        config = AgentConfig()
        budget = sm.storage_migration_slice_budget(config)
        now = large_archive_template["now"]
        runtime_before = sm.read_manifest(owner_root)["domains"]["runtime"]
        victim = runtime_before["sealed_segments"][0]
        victim_path = owner_root / victim["relative_path"]
        withheld_ids = {
            json.loads(line)["payload"]["operation_id"] for line in victim_path.read_bytes().splitlines()
        }
        assert len(withheld_ids) == 113
        withheld_file = tmp_path / "withheld.jsonl"
        victim_path.rename(withheld_file)

        # 模拟故障后迁移器再跑两个完整域轮次，再进入热行清理通道。
        for _ in range(2 * len(sm.DOMAIN_ORDER)):
            sm.run_storage_migration_slice(owner_root, now=now, **budget)

        receipts = _drain_lane(home, now=now, config=config, max_turns=60, stop_when_fault_settled=True)
        assert len(receipts) < 60
        last = receipts[-1]
        assert last["complete"] is False
        assert last["protected"] == {"archive_unverified": 113}
        assert len(last["errors"]) == 1
        err = last["errors"][0]
        assert err["code"] == "STORAGE_MIGRATION_SEGMENT_MISSING"
        assert err["path"] == victim["relative_path"]
        assert err["affected_rows"] == 113
        assert err["first_offset"] == 1 and err["end_offset"] == 113
        assert err["recommended_action"] == "manual_review"
        assert "arc-00000" in err["affected_operation_ids_sample"]

        hot, cold = _assert_all_bodies_intact(conn, owner_root, large_archive_template["expected_payloads"])
        assert len(hot) == 114
        assert withheld_ids <= set(hot)
        assert "arc-01535" in hot
        assert len(cold) == 1423
        assert conn.execute(
            f"SELECT COUNT(*) FROM tool_operation_tombstones WHERE operation_id IN ({','.join('?' for _ in withheld_ids)})",
            tuple(withheld_ids),
        ).fetchone()[0] == 0
        assert sum(r["retired_tool_operations"] for r in receipts) == 1422
    finally:
        conn.close()


def test_110mib_truncated_segment_retains_all_segment_rows_and_resumes_after_restore(
    tmp_path, large_archive_template,
):
    home, owner_root, conn = _clone_large_owner(tmp_path, large_archive_template)
    try:
        now = large_archive_template["now"]
        runtime_before = sm.read_manifest(owner_root)["domains"]["runtime"]
        victim = runtime_before["sealed_segments"][0]
        victim_path = owner_root / victim["relative_path"]
        original_bytes = victim_path.read_bytes()
        withheld_ids = {
            json.loads(line)["payload"]["operation_id"] for line in original_bytes.splitlines()
        }
        assert len(withheld_ids) == 113

        # 单段截短（只留前半截）：即使前半段部分 JSONL 仍可读，整段不可信，全部 113 行必须保留在热库。
        victim_path.write_bytes(original_bytes[: len(original_bytes) // 2])
        receipts_trunc = _drain_lane(home, now=now, max_turns=60, stop_when_fault_settled=True)
        last_trunc = receipts_trunc[-1]
        assert last_trunc["complete"] is False
        assert last_trunc["protected"] == {"archive_unverified": 113}
        err = last_trunc["errors"][0]
        assert err["code"] == "STORAGE_MIGRATION_SEGMENT_MISMATCH"
        assert err["reason"] == "segment_truncated"
        assert err["path"] == victim["relative_path"]
        assert err["affected_rows"] == 113
        assert err["recommended_action"] == "manual_review"

        hot_mid, _ = _assert_all_bodies_intact(
            conn, owner_root, large_archive_template["expected_payloads"],
            skip_cold_paths={victim["relative_path"]},
        )
        assert len(hot_mid) == 114
        assert withheld_ids <= set(hot_mid)

        # 修复归还完整段后重试：安全接续清理剩余 113 行，仅留表尾 1 行，全部 1,536 行仍完整可读。
        victim_path.write_bytes(original_bytes)
        receipts_restored = _drain_lane(home, now=now, max_turns=20)
        assert receipts_restored[-1]["complete"] is True
        assert "errors" not in receipts_restored[-1]
        assert sum(r["retired_tool_operations"] for r in receipts_restored) == 113

        hot_after, cold_after = _assert_all_bodies_intact(
            conn, owner_root, large_archive_template["expected_payloads"],
        )
        assert sorted(hot_after) == ["arc-01535"]
        assert len(cold_after) == 1536
    finally:
        conn.close()


def test_missing_segment_preserves_externalized_blob_refs_and_files(tmp_path):
    home, conn = _seed_owner(tmp_path / "owner")
    try:
        owner_root = Path(home.owner_home_dir)
        now = 1_796_240_000.0
        created = now - 40 * DAY
        blob_refs = {}
        for idx in range(6):
            result = {"ok": True, "output": f"blob-{idx}-" + ("z" * 4096), "effect_outcome": "confirmed"}
            slim, blob = blobs.externalize_tool_result(result, min_chars=1)
            blobs.write_tool_result_blob(owner_root, blob)
            op_id = f"op-{idx:04d}"
            conn.execute(
                "INSERT INTO tool_operations(operation_id,agent_run_id,attempt_id,attempt_generation,"
                "tool_operation_generation,operation_type,canonical_scope,status,handler_started_at,settled_at,"
                "outcome_json,created_at,updated_at) "
                "VALUES(?,'run','attempt-run',1,?,'shell','','SUCCEEDED',?,?,?,?,?)",
                (op_id, idx + 1, created + idx, created + idx + 1,
                 json.dumps({"schema": "managed_operation.v1", "result": slim}), created + idx, created + idx + 2),
            )
            blobs.commit_tool_result_blob(conn, owner_root, op_id, blob, shard_locked=True)
            blob_refs[op_id] = blob
        conn.commit()

        # 拆成两个独立段（每段 3 行，用小字节片预算确保分段发布）
        config = replace(AgentConfig(), retention_scan_slice_entries=3, retention_scan_slice_bytes=1024)
        runtime = _seal_all(owner_root, now=now, expected_highwater=6, config=config)
        assert len(runtime["sealed_segments"]) >= 2
        seg0 = runtime["sealed_segments"][0]
        seg0_ops = {
            json.loads(line)["payload"]["operation_id"]
            for line in (owner_root / seg0["relative_path"]).read_bytes().splitlines()
        }
        (owner_root / seg0["relative_path"]).unlink()

        receipts = _drain_lane(home, now=now, config=config)
        assert receipts[-1]["complete"] is False
        kept_refs = dict(conn.execute("SELECT operation_id,blob_ref FROM tool_operation_result_blobs").fetchall())
        assert set(kept_refs) == seg0_ops | {"op-0005"}
        for op_id in seg0_ops:
            b = blob_refs[op_id]
            assert (owner_root / "data" / "tool_operation_results" / b.digest[:2] / f"{b.digest}.json").is_file()
    finally:
        conn.close()


def test_precommit_recheck_catches_segment_removal_while_waiting_for_write_gate(tmp_path):
    home, conn = _seed_owner(tmp_path / "owner", rows=8)
    try:
        owner_root = Path(home.owner_home_dir)
        now = time.time()
        runtime = _seal_all(owner_root, now=now, expected_highwater=8)
        seg = runtime["sealed_segments"][0]
        seg_path = owner_root / seg["relative_path"]
        # 先跑过影子周期并切到 enforce（确保此时段在盘，且下一轮直接进入 enforce 删除）
        conn.execute("INSERT INTO metadata(key,value) VALUES(?,'enforce') "
                     "ON CONFLICT(key) DO UPDATE SET value='enforce'", (retention._RETIRE_MODE_KEY,))
        conn.commit()

        removed = {"done": False}

        def ambush_commit(op):
            # 在写前校验已完成之后、BEGIN IMMEDIATE 提交之前移走段文件
            if not removed["done"] and seg_path.exists():
                seg_path.unlink()
                removed["done"] = True
            return op()

        receipts = _drain_lane(home, now=now, commit=ambush_commit)
        assert removed["done"] is True
        assert receipts[-1]["complete"] is False
        assert receipts[-1]["errors"][0]["code"] == "STORAGE_MIGRATION_SEGMENT_MISSING"
        assert conn.execute("SELECT COUNT(*) FROM tool_operations").fetchone()[0] == 8
    finally:
        conn.close()


def test_distinguishes_formally_retired_segments_from_missing_active_segments(tmp_path):
    """正式按策略退役的段可继续清理热行；仍列在 sealed_segments 且缺盘的在役段必须阻断受影响行。"""
    t0 = 1_796_000_000.0
    home, conn = _seed_owner(tmp_path / "owner")
    try:
        owner_root = Path(home.owner_home_dir)
        for idx in range(1, 13):
            ts = t0 - 400 * DAY + idx * DAY
            conn.execute(
                "INSERT INTO tool_operations(operation_id,agent_run_id,attempt_id,attempt_generation,"
                "tool_operation_generation,operation_type,canonical_scope,status,handler_started_at,settled_at,"
                "outcome_json,created_at,updated_at) "
                "VALUES(?,'run','attempt-run',1,?,'shell','','SUCCEEDED',?,?,?,?,?)",
                (f"op-{idx:04d}", idx, ts, ts + 1,
                 json.dumps({"result": {"ok": True, "output": "x" * 200}}), ts, ts + 2),
            )
        conn.commit()
        config = replace(AgentConfig(), retention_scan_slice_entries=4, retention_scan_slice_bytes=4096)
        runtime = _seal_all(owner_root, now=t0, expected_highwater=12, config=config)
        assert len(runtime["sealed_segments"]) >= 2

        # 使第一段正式到期退役，同时让第二段意外缺失（仍在 sealed_segments 中未退役）
        def age_second(data):
            segs = data["domains"]["runtime"]["sealed_segments"]
            for seg in segs[1:]:
                seg["sealed_at"] = t0 + 100 * DAY

        sm.update_manifest(owner_root, age_second)
        seg1_path = owner_root / runtime["sealed_segments"][1]["relative_path"]
        seg1_ops = {json.loads(line)["payload"]["operation_id"] for line in seg1_path.read_bytes().splitlines()}
        seg1_path.unlink()

        budget = sm.storage_migration_slice_budget(config)
        for _ in range(2 * len(sm.DOMAIN_ORDER)):
            sm.run_storage_migration_slice(owner_root, now=t0 + 181 * DAY, **budget)
        after_retire = sm.read_manifest(owner_root)["domains"]["runtime"]
        assert after_retire.get("retired", {}).get("segments", 0) >= 1
        assert after_retire["retired"]["ranges"]

        # 保留通道在 t0+181d：即使 seg0 已在策略退役后合法删除，仍可在热库清理；但缺失在役段 seg1 必须阻断其对应行。
        receipts = _drain_lane(home, now=t0 + 181 * DAY, config=config)
        hot_ops = {r[0] for r in conn.execute("SELECT operation_id FROM tool_operations")}
        assert seg1_ops <= hot_ops
        assert "op-0001" not in hot_ops
        assert receipts[-1]["complete"] is False
        assert any(e["code"] == "STORAGE_MIGRATION_SEGMENT_MISSING" for e in receipts[-1]["errors"])
    finally:
        conn.close()


def test_audit_days_zero_late_sealed_pending_and_legacy_rebuild_continuity(tmp_path):
    """覆盖 audit_days=0 永久冷保留、同代补封重叠区间、legal_hold 与 rebuild 后连续性。"""
    home, conn = _seed_owner(
        tmp_path / "owner",
        policy=MemoryRetentionPolicy(audit_days=0, legal_hold_task_ids=("held-task",)),
    )
    try:
        owner_root = Path(home.owner_home_dir)
        now = 1_800_000_000.0
        created = now - 500 * DAY
        task_columns = {row[1]: "" for row in conn.execute("PRAGMA table_info(tasks)") if row[3] and row[4] is None}
        task_columns.update(task_id="held-task", owner_id=home.owner_id, thread_id="")
        conn.execute(f"INSERT INTO tasks({','.join(task_columns)}) VALUES({','.join('?' * len(task_columns))})",
                     tuple(task_columns.values()))
        conn.execute("INSERT INTO task_runs(task_run_id,task_id,status,created_at,updated_at) "
                     "VALUES('tr-held','held-task','done',1,2)")
        conn.execute("INSERT INTO agent_runs(agent_run_id,task_run_id,status,current_attempt_id,created_at,updated_at) "
                     "VALUES('run-held','tr-held','done','att-held',1,2)")
        for idx in range(1, 7):
            status = "UNKNOWN" if idx == 2 else "SUCCEEDED"
            settled = 0.0 if idx == 2 else created + idx + 1
            run = "run-held" if idx == 4 else "run"
            att = "att-held" if idx == 4 else "attempt-run"
            conn.execute(
                "INSERT INTO tool_operations(operation_id,agent_run_id,attempt_id,attempt_generation,"
                "tool_operation_generation,operation_type,canonical_scope,status,handler_started_at,settled_at,"
                "outcome_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (f"op-{idx:04d}", run, att, 1, idx, "shell", "", status, created + idx, settled,
                 json.dumps({"result": {"ok": True, "output": f"v-{idx}"}}), created + idx, created + idx + 2),
            )
        conn.commit()
        expected = _read_hot_bodies(conn)
        # 跳过 op-0002 (pending_rowids=[2]) 先封存 1, 3, 4, 5, 6（字节片预算 1024 使首段先发布并回传 pending）
        config = replace(AgentConfig(), retention_scan_slice_entries=10, retention_scan_slice_bytes=1024)
        budget = sm.storage_migration_slice_budget(config)
        for _ in range(12):
            sm.run_storage_migration_slice(owner_root, now=now, **budget)
        # 结算 op-0002 并跨月推进迁移以触发同代补封（产生 [2,2] 的补封段，与含 1..6 的段范围重叠）
        conn.execute("UPDATE tool_operations SET status='SUCCEEDED', settled_at=? WHERE operation_id='op-0002'",
                     (created + 3,))
        conn.commit()
        expected["op-0002"] = _read_hot_bodies(conn)["op-0002"]
        _seal_all(owner_root, now=now + 32 * DAY, expected_highwater=6, config=config)

        # 模拟重建后连续性换物理代（runtime.db.archive-continuity.json）
        conn.close()
        db_path = owner_root / "runtime.db"
        prev_gen = archive.runtime_archive_generation(owner_root)
        with sqlite3.connect(db_path) as c:
            rows_cnt, digest = 0, 0
            for rid, opid in c.execute("SELECT rowid,operation_id FROM tool_operations"):
                rows_cnt += 1
                digest = (digest + int(hashlib.sha256(f"{rid}\0{opid}".encode()).hexdigest()[:16], 16)) % (1 << 64)
        shutil.copyfile(db_path, owner_root / "runtime.db.new")
        os.replace(owner_root / "runtime.db.new", db_path)
        for suffix in ("-wal", "-shm"):
            (owner_root / f"runtime.db{suffix}").unlink(missing_ok=True)
        curr_gen = archive.runtime_archive_generation(owner_root)
        assert curr_gen != prev_gen
        archive.write_runtime_archive_continuity(owner_root, previous=prev_gen, current=curr_gen,
                                                 rows=rows_cnt, digest=digest, now=now)
        conn = sqlite3.connect(db_path)

        # 拿走仅包含 op-0002 的补封段：即使之前段号跨 1..6，op-0002 仍必须保留，不可误删！
        runtime = sm.read_manifest(owner_root)["domains"]["runtime"]
        patch_seg = next(s for s in runtime["sealed_segments"] if s.get("first_offset") == 2 and s.get("end_offset") == 2)
        patch_backup = tmp_path / "patch-seg.jsonl"
        (owner_root / patch_seg["relative_path"]).rename(patch_backup)

        receipts = _drain_lane(home, now=now, config=config)
        assert receipts[-1]["complete"] is False
        hot, cold = _assert_all_bodies_intact(conn, owner_root, expected)
        # op-0002(缺补封段)、op-0004(legal hold)、op-0006(表尾)保留在热库
        assert set(hot) == {"op-0002", "op-0004", "op-0006"}
        assert set(cold) == set(expected) - {"op-0002"}

        # 归还补封段后重试：仅剩 op-0004(legal hold) 与 op-0006(表尾)
        patch_backup.rename(owner_root / patch_seg["relative_path"])
        receipts2 = _drain_lane(home, now=now, config=config)
        assert receipts2[-1]["complete"] is True
        hot2, _ = _assert_all_bodies_intact(conn, owner_root, expected)
        assert set(hot2) == {"op-0004", "op-0006"}
    finally:
        conn.close()


def test_batch_budget_bounds_uncached_segment_verification_per_call(tmp_path, monkeypatch):
    """按本批候选和可用字节预算核对：单次小预算调用不越界全历史扫描所有冷段。"""
    home, conn = _seed_owner(tmp_path / "owner")
    try:
        owner_root = Path(home.owner_home_dir)
        now = 1_796_240_000.0
        created = now - 40 * DAY
        for idx in range(1, 25):
            conn.execute(
                "INSERT INTO tool_operations(operation_id,agent_run_id,attempt_id,attempt_generation,"
                "tool_operation_generation,operation_type,canonical_scope,status,handler_started_at,settled_at,"
                "outcome_json,created_at,updated_at) "
                "VALUES(?,'run','attempt-run',1,?,'shell','','SUCCEEDED',?,?,?,?,?)",
                (f"op-{idx:04d}", idx, created + idx, created + idx + 1,
                 json.dumps({"result": {"ok": True, "output": "b" * 2048}}), created + idx, created + idx + 2),
            )
        conn.commit()
        config = replace(AgentConfig(), retention_scan_slice_entries=6, retention_scan_slice_bytes=4096)
        runtime = _seal_all(owner_root, now=now, expected_highwater=24, config=config)
        assert len(runtime["sealed_segments"]) >= 3

        conn.execute("INSERT INTO metadata(key,value) VALUES(?,'enforce') "
                     "ON CONFLICT(key) DO UPDATE SET value='enforce'", (retention._RETIRE_MODE_KEY,))
        conn.commit()

        verified_paths: list[str] = []
        real_verify = sm.verify_segment

        def spy_verify(root, segment, **kwargs):
            verified_paths.append(str(segment.get("relative_path")))
            return real_verify(root, segment, **kwargs)

        monkeypatch.setattr(sm, "verify_segment", spy_verify)
        # 预算仅允许 1024 字节未缓存核验：首段可核验通过，遇到第二段时按预算停片，不一次扫描全历史。
        first = retention.maintain_runtime_history_lane(StorageLaneRequest(
            "runtime_history", home, now, {}, StorageLaneBudget(24, 1024, time.monotonic() + 30),
            False, False, None, None, config=config,
        ))
        validate_lane_receipt(first)
        assert first["complete"] is False
        assert first.get("deferred_reason") == "budget_exhausted"
        assert len(verified_paths) == 1
    finally:
        conn.close()
