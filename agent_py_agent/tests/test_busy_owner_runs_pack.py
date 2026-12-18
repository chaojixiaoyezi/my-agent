"""主控 12-18 09:4x 忙户探针转成的用例：监视任务一直在跑的户，已结算运行也要打包。

红（3516caa79，运行页等本轮留存扫描）：every=4（每 4 拍新增一个已结算运行，时钟每拍 +60 秒）240 拍后 30 个旧运行
一个都没打包——新运行写线程文件、在 runs/<日> 里加成员，本轮扫描一直完不成，运行页就一直等。
绿：运行页不等扫描，移走的目录登记给引用视图（retention_scan.record_moved_run_directory），30 个都打包。
every=0（没有新运行）两版都绿：它守的是原停摆——打包期间本轮扫描照样收尾。
"""
from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest

from agent_py_agent.agent.user_space import owner_maintenance
from agent_py_agent.tests.test_fr_monitor_run_pack import NOW, _run, env  # noqa: F401  （env 是夹具）
from agent_py_agent.tests.test_fr_run_pack_with_retention_scan import small_scan_budget

# 主控探针同一上限：240 拍（时钟 4 小时）。12-18 探针在等扫描版本上 every=0 第 57–58 拍全打包、扫描收尾。
_TICKS = 240


@pytest.mark.parametrize("every", [0, 4])
def test_settled_runs_are_packed_on_a_busy_owner(env, monkeypatch, every):  # noqa: F811
    small_scan_budget(monkeypatch)
    roots = [_run(env, n)[1] for n in range(30)]
    start = (NOW + timedelta(days=1, minutes=1)).timestamp()
    added, packed_at, scan_done, marker = 0, None, False, {}
    for tick in range(_TICKS):
        if every and tick % every == 0:
            _run(env, 1000 + added)
            added += 1
        owner_maintenance.run_owner_retention_if_due(env.home, now=start + tick * 60)
        marker = json.loads((Path(env.home.owner_data_dir) / "maintenance.json").read_text())
        scan_done = scan_done or marker.get("retention_scan_partial") is False
        if packed_at is None and not any(root.exists() for root in roots):
            packed_at = tick
        if packed_at is not None and (every or scan_done):
            break
    assert packed_at is not None and (every or scan_done), {
        "ticks": tick + 1, "old_runs_left": sum(root.exists() for root in roots), "new_runs": added,
        "scan_done": scan_done, "deferred": (marker.get("storage_maintenance") or {}).get("deferred_reason"),
        "pin_pacing": marker.get("retention_pin_pacing")}
