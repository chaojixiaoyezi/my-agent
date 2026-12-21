"""主控 12-18：运行页整目录打包与本轮留存扫描交错时，留存不再停摆。

停摆根因（3e5964612）：每拍先推进本轮留存扫描（引用视图把 runs/<日> 列为目录单元，跨拍才建完），随后运行页
（owner_maintenance._run_workspace_lock_page → run_workspace_locks → run_dir_pack）把已结算运行整目录移出
runs/<日>。下一拍视图核到成员变化就记一次失败，同一轮 3 次即转热（retention_scan._fail_unit），热单元要墙钟
静默 300 秒才重读（_probe_hot）；视图发布不了，整户 deferred_reason=retention_not_safe。

现在运行页每移走一个运行目录，就像留存登记自己的删除那样登记给当前引用视图
（retention_scan.record_moved_run_directory）；视图复核 runs/<日> 时按“原集合减已登记的移走”接受，不再转热。
运行页也就不必等扫描（忙户上扫描可能一直完不成，见 test_busy_owner_runs_pack）。

本用例只把留存扫描（apply_owner_retention 之内）的单片预算压到 4 个条目，让本轮扫描确定地跨好几拍。
红（3e5964612）：feishu 整户 retention_not_safe，本轮扫描不收尾。绿：30 个运行都打包，两天后留存照常放行。
"""
from __future__ import annotations

import functools
import json
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from agent_py_agent.agent.memory_store.retention_scan_budget import RetentionScanBudget
from agent_py_agent.agent.user_space import owner_maintenance
from agent_py_agent.tests.test_fr_monitor_run_pack import _run, env  # noqa: F401  （env 是夹具）

# 实测（12-18 等扫描版本 6 路并发）：第一天 72–86 拍、第二天 22–24 拍；更重并发时见过一次超过 200 拍，
# 上限取 1000 拍，超过按续作不收敛报错。
_TICKS = 1000


def small_scan_budget(monkeypatch):
    """只在 apply_owner_retention 之内把留存扫描单片预算压到 4 个条目（只按条目计）；其它通道照原预算。"""
    real_apply = owner_maintenance.apply_owner_retention

    @functools.wraps(real_apply)
    def apply(*args, **kwargs):
        with monkeypatch.context() as small:
            small.setattr(RetentionScanBudget, "default",
                          classmethod(lambda cls, config=None: cls(4, 1 << 40, time.monotonic() + 3600)))
            return real_apply(*args, **kwargs)

    monkeypatch.setattr(owner_maintenance, "apply_owner_retention", apply)


def maintenance_day(run_root, days=1):
    """按写者目录的本地日期走到次日中午：宽限已过，第一拍仍覆盖这批运行。"""
    return (datetime.fromisoformat(run_root.parent.name) + timedelta(days=days, hours=12)).timestamp()


def _day(home, now):
    for _ in range(_TICKS):
        if not owner_maintenance.run_owner_retention_if_due(home, now=now).ran:
            return json.loads((Path(home.owner_data_dir) / "maintenance.json").read_text())
    pytest.fail(f"owner maintenance still due after {_TICKS} ticks at one clock step")


def test_runs_packed_during_the_retention_scan_do_not_stall_it(env, monkeypatch):  # noqa: F811
    small_scan_budget(monkeypatch)
    roots = [_run(env, n)[1] for n in range(30)]
    reports = [_day(env.home, maintenance_day(roots[0], day) + day * 60) for day in (1, 2)]
    left = [root.name for root in roots if root.exists()]
    final = reports[-1]
    assert not left and final.get("retention_scan_partial") is False, {
        "loose_runs": len(left), "final_scan_partial": final.get("retention_scan_partial"),
        "deferred": final.get("storage_maintenance", {}).get("deferred_reason"),
        "pin_pacing": final.get("retention_pin_pacing")}
