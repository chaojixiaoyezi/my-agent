"""不可列期间冷段与有界控制写沿用历史计量。没有完整基线时仍拒绝，恢复后自动接续。"""
from __future__ import annotations

import hashlib
import json
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path

import pytest

from agent_py_agent.agent.user_space import owner_quota, storage_migration


@pytest.mark.parametrize("owner", ["local/main", "providers/feishu/users/synthetic"])
@pytest.mark.parametrize("measured", [True, False], ids=["with-baseline", "first-scan"])
def test_consumers_get_the_actual_reason_then_continue_when_usage_can_be_measured(
    tmp_path: Path, owner: str, measured: bool,
) -> None:
    owner_root = tmp_path / "owners" / owner
    workspace = owner_root / "workspace"
    workspace.mkdir(parents=True)
    (owner_root / "quota.json").write_text(json.dumps({"max_disk_mb": 1024}), encoding="utf-8")

    for idx in range(150):
        (workspace / f"a_{idx:03d}.txt").write_bytes(b"a")
    locked = workspace / "z_locked"
    locked.mkdir()
    (locked / "inside.bin").write_bytes(b"x" * 16)

    if measured:
        baseline = owner_quota.reconcile_owner_quota_slice(owner_root, max_entries=1000, max_ms=5000)
        assert baseline["complete"] and baseline["usage_authoritative"]
    locked.chmod(0)
    try:
        for _ in range(3):
            report = owner_quota.reconcile_owner_quota_slice(owner_root, max_entries=1000, max_ms=5000)
            assert report["complete"] is True
            assert not report["usage_authoritative"]

        # 目录不再可核验时，新的暂存空间不是零增长。
        payload = b'{"seq":1}\n'
        segment = {
            "relative_path": "data/cold_segments/2026-12/seg-0001.jsonl",
            "sha256": hashlib.sha256(payload).hexdigest(),
            "bytes": len(payload),
            "rows": 1,
        }
        step_result = {
            "source_generation": "gen-1",
            "snapshot_end": 1,
            "source_highwater": 1,
            "rows": 1,
            "bytes": len(payload),
            "complete": True,
            "copy_start": {"source_highwater": 0},
            "retained_segments": [(segment, payload)],
            "new_segments": [],
        }
        with ExitStack() as held:
            migrated = storage_migration.materialize_retained_segments(owner_root, deepcopy(step_result), held)

        # 在迁移提交后另开准入，确认第二笔增长也能按实际差额入账。
        enforcer = owner_quota.owner_quota_enforcer_from_policy(owner_root)
        scheduler_file = owner_root / "data" / "scheduler" / "jobs.json"
        scheduler_file.parent.mkdir(parents=True, exist_ok=True)
        scheduler_blocked_reason = None
        try:
            with enforcer.admission() as admission:
                admission.check(
                    [owner_quota.OwnerQuotaChange(scheduler_file, 64)],
                    bounded_control_growth_bytes=65536,
                )
                scheduler_file.write_bytes(b"a" * 64)
        except owner_quota.OwnerQuotaUnavailable as exc:
            scheduler_blocked_reason = exc.reason_code
    finally:
        locked.chmod(0o700)

    if measured:
        assert migrated["complete"] is True and scheduler_blocked_reason is None
        assert (owner_root / segment["relative_path"]).read_bytes() == payload
        assert scheduler_file.read_bytes() == b"a" * 64
        ledger = owner_quota._read_quota_ledger(owner_root)
        assert ledger["used_bytes"] == baseline["used_bytes"] + len(payload) + 64
        assert ledger["inode_count"] == baseline["inode_count"] + 2
        assert not ledger["usage_authoritative"] and ledger["dirty_since"] is not None
        assert not ledger["reservations"] and not ledger["reserved_bytes"]
    else:
        assert migrated["complete"] is False
        assert migrated["deferred"]["reason"] == scheduler_blocked_reason == "quota_unlistable:EACCES"
        assert "workspace/z_locked" in migrated["deferred"]["detail"]
        assert not (owner_root / segment["relative_path"]).exists() and not scheduler_file.exists()

    healed = owner_quota.reconcile_owner_quota_slice(owner_root, max_entries=1000, max_ms=5000)
    assert healed["complete"] and owner_quota._read_quota_ledger(owner_root)["usage_authoritative"]
    assert healed["used_bytes"] == owner_quota.owner_logical_usage_bytes(owner_root, exact=True)
    with ExitStack() as held:
        migrated = storage_migration.materialize_retained_segments(owner_root, deepcopy(step_result), held)
    assert migrated["complete"] is True
    assert (owner_root / segment["relative_path"]).read_bytes() == payload
    with enforcer.admission() as admission:
        admission.check([owner_quota.OwnerQuotaChange(scheduler_file, 64)], bounded_control_growth_bytes=65536)
        scheduler_file.write_bytes(b"a" * 64)
    assert scheduler_file.stat().st_size == 64
