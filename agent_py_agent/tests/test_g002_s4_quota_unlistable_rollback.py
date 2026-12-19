"""任务 002 子代理 4 回滚兼容性红测试：配额区宿主计费子树列目录失败（unlistable）后回滚 1208 导致脏账丢失与配额绕过。

出处：
- 新版（4be6c6cc0 / 225118acc）：
  agent_py_agent/agent/user_space/owner_quota.py:2228, 2290-2291, 2329-2341, 2831-2834, 2857-2861
- 旧版 1208（155d6e71a）：
  agent_py_agent/agent/user_space/owner_quota.py:383-471, 2211-2226, 2317-2327, 2444-2454, 2574-2647
  agent_py_agent/agent/user_space/owner_maintenance.py:1620-1643
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agent_py_agent.agent.user_space import owner_quota
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)

_QUOTA_MB = 10
_QUOTA_BYTES = _QUOTA_MB * 1024 * 1024
_HOST_SUBTREE_BYTES = 12 * 1024 * 1024
_NEW_WRITE_BYTES = 4 * 1024 * 1024

_PROBE_1208 = """
import json
import sys
from pathlib import Path

from agent_py_agent.agent.user_space import owner_quota
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)

payload = json.load(sys.stdin)
base = Path(payload["base"])
quota_bytes = int(payload["quota_bytes"])
write_bytes = int(payload["write_bytes"])

home = home_paths(base / "home")
owner = resolve_owner_home(base / "home", OwnerIdentity.local_main())
paths = home_paths_with_owner(home, owner)
root = Path(paths.owner_home_dir)

pending_before = owner_quota.owner_quota_reconcile_pending(root, require_ledger=True)
if pending_before:
    # 1208 接管续扫：最多推进两轮完整对账（若第一轮为脏续片，第二轮应重扫全盘并量到已恢复目录）
    for _ in range(16):
        step = owner_quota.reconcile_owner_quota_slice(root, max_entries=512, max_ms=500)
        if step["complete"] and not owner_quota.owner_quota_reconcile_pending(root, require_ledger=True):
            break

ledger = json.loads((root / ".owner-quota-ledger.json").read_text(encoding="utf-8"))
pending_after = owner_quota.owner_quota_reconcile_pending(root, require_ledger=True)
pressure = owner_quota.owner_quota_pressure(root)

enforcer = owner_quota.OwnerQuotaEnforcer(root, max_bytes=quota_bytes)
target = root / "workspace" / "over_quota_after_rollback.bin"
admitted = False
refusal_type = ""
try:
    with enforcer.reserve([owner_quota.OwnerQuotaChange(target, final_size=write_bytes)]):
        with target.open("wb") as handle:
            handle.truncate(write_bytes)
        admitted = True
except (owner_quota.OwnerQuotaExceeded, owner_quota.OwnerQuotaUnavailable) as exc:
    refusal_type = type(exc).__name__

exact_bytes = owner_quota.owner_logical_usage_bytes(root, exact=True)
print(json.dumps({
    "pending_before": pending_before,
    "pending_after": pending_after,
    "ledger_used_bytes": ledger["used_bytes"],
    "exact_disk_bytes": exact_bytes,
    "usage_authoritative": ledger.get("usage_authoritative"),
    "dirty_since": ledger.get("dirty_since"),
    "cursor_unlistable": ledger.get("reconcile_cursor", {}).get("unlistable"),
    "pressure": pressure,
    "over_quota_admitted": admitted,
    "refusal_type": refusal_type,
}))
"""


def _release_1208_root() -> Path:
    raw = os.environ.get("MY_AGENT_RELEASE_1208_EXPORT", "").strip()
    if not raw:
        pytest.fail("MY_AGENT_RELEASE_1208_EXPORT environment variable is required")
    export_root = Path(raw).expanduser().resolve(strict=True)
    assert (export_root / "agent_py_agent" / "agent" / "user_space" / "owner_quota.py").is_file()
    return export_root


def _prepare_owner_with_billed_host_subtree(base: Path, rel_parts: tuple[str, ...]) -> tuple[Path, Path]:
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("chmod 000 does not block root")
    home = ensure_my_agent_home(base / "home")
    owner = ensure_owner_home(base / "home", OwnerIdentity.local_main())
    paths = home_paths_with_owner(home, owner)
    root = Path(paths.owner_home_dir)
    (root / "quota.json").write_text(json.dumps({"max_disk_mb": _QUOTA_MB}), encoding="utf-8")

    # 准备 >128 个小文件，使 1208 前台准入走账本基线核验路径而非 128 项以内全量小目录快照。
    workspace = root / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    for idx in range(135):
        (workspace / f"item_{idx:03d}.txt").write_bytes(b"x" * 64)

    # 在同样计入配额但归属 _quota_host_managed 的子树内放入 12 MiB 文件（单目录即已超 10 MiB 配额上限）。
    subtree = root.joinpath(*rel_parts)
    subtree.mkdir(parents=True, exist_ok=True)
    payload = subtree / "billed_payload.bin"
    with payload.open("wb") as handle:
        handle.truncate(_HOST_SUBTREE_BYTES)
    return root, subtree


def _run_1208_probe(export_1208: Path, base: Path) -> dict:
    env = {**os.environ, "PYTHONPATH": str(export_1208)}
    gil_flags = ("-X", "gil=0") if hasattr(sys, "_is_gil_enabled") and not sys._is_gil_enabled() else ()
    proc = subprocess.run(
        [sys.executable, "-B", *gil_flags, "-c", _PROBE_1208],
        cwd=str(export_1208),
        env=env,
        input=json.dumps({
            "base": str(base),
            "quota_bytes": _QUOTA_BYTES,
            "write_bytes": _NEW_WRITE_BYTES,
        }),
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return json.loads(proc.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize(
    "host_subtree",
    [
        ("compact", "archive"),
        ("data", "governance_reviews"),
    ],
)
def test_partial_unlistable_cursor_rolled_back_to_1208_must_not_publish_false_authoritative_quota(
    tmp_path: Path,
    host_subtree: tuple[str, ...],
) -> None:
    """新版扫过权限暂不可列的宿主计费子树并在半途落盘 unlistable 游标后，目录恢复且回滚到 1208：
    1208 不认识 unlistable，若游标未同时置 metadata_invalidated/dirty，1208 会从后继位置续扫完并把漏计 12 MiB
    的账本标为 usage_authoritative=True、dirty_since=None，擦除 unlistable 且放行超配额写入。
    """
    export_1208 = _release_1208_root()
    root, locked_dir = _prepare_owner_with_billed_host_subtree(tmp_path, host_subtree)

    locked_dir.chmod(0)
    try:
        step = owner_quota.reconcile_owner_quota_slice(root, max_entries=60, max_ms=500)
    finally:
        locked_dir.chmod(0o700)

    assert step["complete"] is False, step
    ledger_5ed7 = json.loads((root / ".owner-quota-ledger.json").read_text(encoding="utf-8"))
    assert ledger_5ed7["reconcile_cursor"].get("unlistable") == [
        {"path": "/".join(host_subtree), "reason": "quota_unlistable:EACCES"}
    ]

    rolled_back = _run_1208_probe(export_1208, tmp_path)
    assert not rolled_back["over_quota_admitted"], rolled_back
    assert rolled_back["ledger_used_bytes"] >= _HOST_SUBTREE_BYTES, rolled_back


def test_completed_unlistable_pass_rolled_back_to_1208_must_remain_dirty_and_refuse_over_quota_write(
    tmp_path: Path,
) -> None:
    """新版整轮对账在 compact/archive 不可列时跑完并落盘 unlistable 后，目录恢复且回滚到 1208：
    1208 读账本忽略 unlistable，若新版落盘时清掉了 dirty_since 并标 usage_authoritative=True，
    回滚后 1208 会认为配额无需重扫（pending_before=False）并直接放行超配额写入。
    """
    export_1208 = _release_1208_root()
    root, locked_dir = _prepare_owner_with_billed_host_subtree(tmp_path, ("compact", "archive"))

    locked_dir.chmod(0)
    try:
        for _ in range(16):
            step = owner_quota.reconcile_owner_quota_slice(root, max_entries=512, max_ms=500)
            if step["complete"]:
                break
        else:
            pytest.fail("5ed76b143 quota pass did not complete within 16 slices")
    finally:
        locked_dir.chmod(0o700)

    rolled_back = _run_1208_probe(export_1208, tmp_path)
    assert rolled_back["pending_before"] is True, rolled_back
    assert not rolled_back["over_quota_admitted"], rolled_back
    assert rolled_back["ledger_used_bytes"] >= _HOST_SUBTREE_BYTES, rolled_back
