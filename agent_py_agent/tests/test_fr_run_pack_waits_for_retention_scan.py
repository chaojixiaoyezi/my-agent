"""主控 12-18 06:5x：真实路径 local/main 整户留存停摆（f2d8744c1 上验收用例 3/3，3e5964612 上并发跑时 1/2）。

根因（同一户的维护拍内交错）：每一拍先由留存推进引用视图（retention_scan 的单元式引用构建，跨拍建完），紧接着
运行页（owner_maintenance._run_workspace_lock_page → run_workspace_locks → run_dir_pack）把已结算运行整目录移出
runs/<日>。视图把 runs/<日> 列为目录单元，下一拍核到成员变化就记它一次失败；失败只在整轮建完时清零，同一轮
3 次即转热（retention_scan._fail_unit），热单元要监视路径墙钟静默满 300 秒才回到重读（_probe_hot）。视图发布
不了，retention_scan_partial 一直为真，整户 deferred_reason=retention_not_safe；同源无推进 3 次后 pacing 停放，
再等一个维护周期（owner_maintenance._record_pin_pacing、_pin_scan_held）。

本用例只把留存扫描（apply_owner_retention 之内）的单片预算压到 4 个条目（只按条目计，不看墙钟），让本轮扫描
确定地跨好几拍；运行页和其它存储通道用原预算。
红（3e5964612）：本轮留存还没扫完（引用视图还在建）时，就有运行被整目录打包。
绿：本轮留存扫完之前运行页原样留着续点；扫完后 30 个运行都打包，两天后留存照常放行。
"""
from __future__ import annotations

import functools
import json
import time
from datetime import timedelta
from pathlib import Path

import pytest

from agent_py_agent.agent import user_space
from agent_py_agent.agent.memory_store.retention_scan_budget import RetentionScanBudget
from agent_py_agent.agent.user_space import owner_maintenance, run_dir_pack
from agent_py_agent.tests.test_fr_monitor_run_pack import NOW, _run, env  # noqa: F401  （env 是夹具）

# 实测（12-18 修复后本用例 6 路并发各跑一次）：第一天 72–86 拍、第二天 22–24 拍；更重并发时见过一次超过 200 拍，
# 上限取 1000 拍，超过按续作不收敛报错。
_TICKS = 1000


def _day(home, now):
    for _ in range(_TICKS):
        if not owner_maintenance.run_owner_retention_if_due(home, now=now).ran:
            return json.loads((Path(home.owner_data_dir) / "maintenance.json").read_text())
    pytest.fail(f"owner maintenance still due after {_TICKS} ticks at one clock step")


def test_runs_wait_for_the_retention_scan_before_they_are_packed(env, monkeypatch):  # noqa: F811
    scan = {"partial": None}
    real_apply = owner_maintenance.apply_owner_retention

    @functools.wraps(real_apply)
    def apply(*args, **kwargs):
        with monkeypatch.context() as small:
            small.setattr(RetentionScanBudget, "default",
                          classmethod(lambda cls, config=None: cls(4, 1 << 40, time.monotonic() + 3600)))
            report = real_apply(*args, **kwargs)
        scan["partial"] = report.scan_partial
        return report

    packed_while_scanning = []
    real_pack = run_dir_pack.pack_run_directory

    @functools.wraps(real_pack)
    def pack(root, *args, **kwargs):
        if scan["partial"] is not False:
            packed_while_scanning.append(Path(root).name)
        return real_pack(root, *args, **kwargs)

    monkeypatch.setattr(owner_maintenance, "apply_owner_retention", apply)
    monkeypatch.setattr(run_dir_pack, "pack_run_directory", pack)
    monkeypatch.setattr(user_space, "pack_run_directory", pack, raising=False)
    roots = [_run(env, n)[1] for n in range(30)]
    reports = [_day(env.home, (NOW + timedelta(days=day, minutes=day)).timestamp()) for day in (1, 2)]
    left = [root.name for root in roots if root.exists()]
    final = reports[-1]
    assert not packed_while_scanning and not left and final.get("retention_scan_partial") is False, {
        "packed_while_scanning": len(packed_while_scanning), "loose_runs": len(left),
        "final_scan_partial": final.get("retention_scan_partial"),
        "deferred": final.get("storage_maintenance", {}).get("deferred_reason"),
        "pin_pacing": final.get("retention_pin_pacing")}
