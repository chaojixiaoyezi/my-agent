"""g002 s2 红测试 4（4be6c6cc0）：超过 128 项的有限配额 owner 存在一个持续不可列目录时，账本一直处于 dirty / non-authoritative，
导致等待账本变干净的旧存储冷段封存迁移、调度器有界控制写与永久资产保底余量永久卡死在 reconciliation_pending。

出处：
- agent_py_agent/agent/user_space/owner_quota.py:443-463, 2333-2336, 2931-2940
- agent_py_agent/agent/user_space/storage_migration.py:551-559
"""
from __future__ import annotations

import hashlib
import json
from contextlib import ExitStack
from pathlib import Path

from agent_py_agent.agent.user_space import owner_quota, storage_migration


def test_persistently_dirty_quota_from_unlistable_dir_blocks_migration_and_bounded_control_forever(
    tmp_path: Path,
) -> None:
    owner_root = tmp_path / "owner"
    workspace = owner_root / "workspace"
    workspace.mkdir(parents=True)
    (owner_root / "quota.json").write_text(json.dumps({"max_disk_mb": 1024}), encoding="utf-8")

    for idx in range(150):
        (workspace / f"a_{idx:03d}.txt").write_bytes(b"a")
    locked = workspace / "z_locked"
    locked.mkdir()
    (locked / "inside.bin").write_bytes(b"x" * 16)

    # 先完成一轮干净基线对账，再让 z_locked 变为 000 并连续跑满多轮后台对账。
    owner_quota.reconcile_owner_quota_slice(owner_root, max_entries=1000, max_ms=5000)
    locked.chmod(0)
    try:
        for _ in range(3):
            report = owner_quota.reconcile_owner_quota_slice(owner_root, max_entries=1000, max_ms=5000)
            assert report["complete"] is True

        # 1. 旧存储冷段迁移（retained_copy=True）每拍都在等账本变干净，永久返回 reconciliation_pending。
        payload = b'{"seq":1}\n'
        segment = {
            "relative_path": "data/cold_segments/seg-0001.jsonl",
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
            migrated = storage_migration.materialize_retained_segments(owner_root, step_result, held)

        # 2. 调度器等有界控制写（bounded_control_growth_bytes=65536）同样因 usage_authoritative=False 永久被拒。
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
        except owner_quota.OwnerQuotaUnavailable as exc:
            scheduler_blocked_reason = exc.reason_code
    finally:
        locked.chmod(0o700)

    assert migrated.get("complete") is True and scheduler_blocked_reason is None, (
        f"consumers permanently stuck waiting for dirty quota to become clean: "
        f"migration_deferred={migrated.get('deferred')}, scheduler_blocked_reason={scheduler_blocked_reason}"
    )
