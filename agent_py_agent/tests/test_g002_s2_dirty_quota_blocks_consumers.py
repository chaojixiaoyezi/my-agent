"""g002 s2 红测试 4（4be6c6cc0）：超过 128 项的有限配额 owner 存在一个持续不可列目录时，账本一直处于 dirty / non-authoritative，
新增内容须有可核验的用量依据；读取恢复后，冷段和有界控制写自动重新获准。

出处：
- agent_py_agent/agent/user_space/owner_quota.py:443-463, 2333-2336, 2931-2940
- agent_py_agent/agent/user_space/storage_migration.py:551-559
"""
from __future__ import annotations

import hashlib
import json
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path

import pytest

from agent_py_agent.agent.user_space import owner_quota, storage_migration


@pytest.mark.parametrize("owner", ["local/main", "providers/feishu/users/synthetic"])
def test_consumers_get_the_actual_reason_then_continue_when_usage_can_be_measured(
    tmp_path: Path, owner: str,
) -> None:
    owner_root = tmp_path / owner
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

        # 目录不再可核验时，新的暂存空间不是零增长。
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
            migrated = storage_migration.materialize_retained_segments(owner_root, deepcopy(step_result), held)

        # 有界增长仍是增长；不能把历史读数当作当前可证明的上限。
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

    assert migrated["complete"] is False
    assert migrated["deferred"]["reason"] == scheduler_blocked_reason == "quota_unlistable:EACCES"
    assert "workspace/z_locked" in migrated["deferred"]["detail"]
    assert not (owner_root / segment["relative_path"]).exists() and not scheduler_file.exists()

    healed = owner_quota.reconcile_owner_quota_slice(owner_root, max_entries=1000, max_ms=5000)
    assert healed["complete"] and owner_quota._read_quota_ledger(owner_root)["usage_authoritative"]
    with ExitStack() as held:
        migrated = storage_migration.materialize_retained_segments(owner_root, deepcopy(step_result), held)
    assert migrated["complete"] is True
    assert (owner_root / segment["relative_path"]).read_bytes() == payload
    with enforcer.admission() as admission:
        admission.check([owner_quota.OwnerQuotaChange(scheduler_file, 64)], bounded_control_growth_bytes=65536)
        scheduler_file.write_bytes(b"a" * 64)
    assert scheduler_file.stat().st_size == 64
