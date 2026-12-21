"""已结算的运行每拍至少前进一个有界目录项，即使开页就被抢占。"""
from __future__ import annotations

from functools import wraps
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import bounded_walk
from agent_py_agent.agent.user_space import owner_maintenance, run_dir_pack, run_workspace_locks
from agent_py_agent.tests.test_fr_monitor_run_pack import _run, env  # noqa: F401
from agent_py_agent.tests.test_fr_run_pack_with_retention_scan import maintenance_day


@pytest.mark.parametrize(("seam", "operation"), [
    (run_workspace_locks, "_packer"), (owner_maintenance, "directory_page"), (run_dir_pack, "_walk"),
], ids=["page-open", "directory-entry", "pack-inspection"])
def test_expired_page_packs_one_settled_run_then_yields(env, monkeypatch, seam, operation):  # noqa: F811
    roots = [_run(env, idx)[1] for idx in range(2)]
    now = maintenance_day(roots[0])
    # 只在指定边界推进运行页与目录分页器的单调时钟；不等真实 CPU，不模拟目录、归属或结算结果。
    seconds = 0.0
    clock = SimpleNamespace(monotonic=lambda: seconds)
    monkeypatch.setattr(run_workspace_locks, "time", clock)
    monkeypatch.setattr(bounded_walk, "time", clock)
    original = getattr(seam, operation)

    @wraps(original)
    def preempt(*args, **kwargs):
        nonlocal seconds
        seconds += 1.0
        return original(*args, **kwargs)

    monkeypatch.setattr(seam, operation, preempt)
    previous = {}
    cursor = None
    observed = []
    for _ in roots:
        receipt = owner_maintenance._run_workspace_lock_page(
            env.home, SimpleNamespace(legal_hold=False, load_errors=()), now, cursor, previous,
        )
        observed.append((receipt["packed_runs"], sum(root.exists() for root in roots)))
        previous = {"run_workspace_locks": receipt}
        cursor = receipt["cursor"]
    assert observed == [(1, 1), (1, 0)]
