"""主控 12-18 09:3x owner 配额自愈 P1：配额区里列不了的目录（权限 000）以前让这一户每拍维护都失败
（owner_quota._sorted_quota_entries 只接 FileNotFoundError，PermissionError 一路抛到 run_owner_retention_if_due）。

红（3516caa79）：维护拍抛 PermissionError。
绿：这一拍照常跑完，维护回执里有 quota_unlistable:EACCES 和相对目录，目录里的文件不动；目录能读以后下一轮照常量到。
"""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from agent_py_agent.agent.user_space import owner_maintenance
from agent_py_agent.agent.user_space.owner_quota import _read_quota_ledger
from agent_py_agent.tests.test_fr_pack_bundles_facts import CHANNELS, _env

_BIG = 8 << 20  # 稀疏文件，只占名义大小，让“量到没量到”远大于维护自身写盘的波动


def _day(env, now):
    for _ in range(64):
        if not owner_maintenance.run_owner_retention_if_due(env.home, now=now).ran:
            return (Path(env.home.owner_data_dir) / "maintenance.json").read_text()
    pytest.fail("owner maintenance still due after 64 ticks at one clock step")


def _used(env):
    return _read_quota_ledger(Path(env.root).resolve())["used_bytes"]


@pytest.mark.parametrize("channel", CHANNELS)
def test_an_unlistable_quota_directory_is_skipped_counted_then_measured(tmp_path, channel):
    env = _env(tmp_path, channel)
    locked = env.workspace / "locked-quota-dir"
    locked.mkdir(parents=True, exist_ok=True)
    body = locked / "inside.bin"
    with body.open("wb") as handle:
        handle.truncate(_BIG)
    start = time.time()
    locked.chmod(0)
    try:
        receipt = _day(env, start + 120)
    finally:
        locked.chmod(0o700)
    assert "quota_unlistable:EACCES" in receipt and "locked-quota-dir" in receipt, receipt[:3000]
    assert body.stat().st_size == _BIG
    skipped = _used(env)
    for day in range(2, 6):
        receipt = _day(env, start + 120 * day)
        if "quota_unlistable" not in receipt and _used(env) - skipped >= _BIG:
            break
    else:
        pytest.fail(f"not measured again: used {_used(env)} vs {skipped}; receipt {receipt[:2000]}")
