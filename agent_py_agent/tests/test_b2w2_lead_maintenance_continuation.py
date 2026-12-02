"""积压的 owner 维护续片按 CPU 份额续拍；无推进、非积压或份额为 0 的部分维护仍按扫描间隔兜底（不自激）。"""
from __future__ import annotations

import json
import threading
import time
from collections import OrderedDict
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.scheduler.due_index import SchedulerDueIndex

BACKLOG_LANE = {"complete": False, "deferred_reason": "budget_exhausted", "items": 128}


# 函数用途: 构造只含唤醒提示所需字段的 Gateway 上下文；扫描间隔 60 秒，远大于观测窗口。
def _context(tmp_path, **config):
    from agent_py_agent.agent.owner_scoped_pool import ActiveOwnerRegistry

    home = SimpleNamespace(root=tmp_path, owners_dir=tmp_path / "owners", global_index_dir=tmp_path / "global_index",
                           owner_home_dir=tmp_path / "owners/local/main")
    index = SchedulerDueIndex(home.global_index_dir / "scheduler_due.sqlite3")
    settings = {"owner_agent_pool_max_agents": 128, "background_owner_workers": 8,
                "owner_maintenance_scan_interval_seconds": 60, **config}
    base = SimpleNamespace(config=SimpleNamespace(**settings), home_paths=home,
                           scheduler_repository=SimpleNamespace(due_index=index),
                           _active_owner_registry=ActiveOwnerRegistry())
    return SimpleNamespace(agent=base), home


# 函数用途: 写 base owner 的保留策略与一份部分维护标记（是否停滞与通道回执由参数给出）。
def _write_marker(home, *, stalled, lane):
    from agent_py_agent.agent.user_space.owner_maintenance import _maintenance_state_path

    owner = home.owner_home_dir
    owner.mkdir(parents=True, exist_ok=True)
    (owner / "retention.json").write_text(json.dumps({"maintenance_enabled": True,
                                                      "maintenance_interval_seconds": 86400}))
    path = _maintenance_state_path(owner)
    path.parent.mkdir(parents=True, exist_ok=True)
    now = time.time()
    path.write_text(json.dumps({
        "schema_generation": 1, "maintenance_epoch": 1, "last_attempt_at": now,
        "maintenance_partial": True, "maintenance_partial_stalled": stalled, "maintenance_partial_attempt_at": now,
        "storage_maintenance": {"schema_generation": 1, "maintenance_epoch": 1,
                                "lane_reports": {"runtime_history": lane}},
    }))


class _Controller:
    """维护控制器替身：每拍写一次部分维护标记，记录拍数。"""

    def __init__(self, home, *, stalled, lane):
        self._base_home = home
        self._priority = OrderedDict()
        self._startup_started_at = None
        self.ticks = 0
        self.reached = threading.Event()
        self._stalled, self._lane = stalled, lane

    # 函数用途: 记一拍并写下本拍结束时的维护标记。
    def tick(self):
        self.ticks += 1
        _write_marker(self._base_home, stalled=self._stalled, lane=self._lane)
        if self.ticks >= 5:
            self.reached.set()
        return {}


# LLM: 真实提示设施（timer、owner 活动索引、发现绑定）加真实 _run_hinted_controller 循环；只有维护控制器是替身。
# 函数用途: 跑循环直到达到 5 拍或观测窗口结束，返回拍数；无论成败都关闭循环与提示线程。
def _run_loop(tmp_path, *, window, stalled=False, lane=BACKLOG_LANE, **config):
    from agent_py_agent.cli import gateway_loops as loops

    context, home = _context(tmp_path, **config)
    hints = loops._OwnerWakeHints(context)
    controller = _Controller(home, stalled=stalled, lane=lane)
    hints.bind_controller("maintenance", controller)
    stop = threading.Event()
    site = loops._LoopSite("owner-maintenance", "gateway_owner_maintenance.tick", "owner-maintenance", 60.0)
    thread = threading.Thread(target=loops._run_hinted_controller, args=(controller, stop, site), daemon=True)
    try:
        hints.start()
        thread.start()
        controller.reached.wait(window)
        return controller.ticks
    finally:
        stop.set()
        try:
            hints.close()
        finally:
            thread.join(5)
            assert not thread.is_alive(), "maintenance loop leaked after cleanup"
            assert not hints.timer.snapshot()["running"], "timer leaked after cleanup"


# LLM: 基线（78aee35b1）在第一拍之后只因首次布防的过去时刻再醒一次，随后等 60 秒兜底：10 秒内恰好 2 拍。
# 函数用途: 验证有推进且通道因片预算用尽而停的积压续片在扫描间隔之前连续续拍。
def test_backlog_continuation_beats_again_before_the_scan_interval(tmp_path):
    assert _run_loop(tmp_path, window=10.0) >= 5


# 函数用途: 验证无推进（停滞）、非积压原因（源变更重扫）与份额为 0 时仍只按扫描间隔兜底，不自激续拍。
@pytest.mark.parametrize("case", ["stalled", "source_changed", "share_zero"])
def test_partial_maintenance_without_backlog_progress_keeps_the_scan_interval(tmp_path, case):
    if case == "stalled":
        ticks = _run_loop(tmp_path, window=1.5, stalled=True)
    elif case == "source_changed":
        ticks = _run_loop(tmp_path, window=1.5,
                          lane={"complete": False, "deferred_reason": "projection_source_changed"})
    else:
        ticks = _run_loop(tmp_path, window=1.5, storage_migration_cpu_budget_percent=0)
    assert ticks <= 2


# 函数用途: 验证续片间隔按 CPU 份额折算（与存储迁移片后节流同式），有下限与上限，份额 0 时不加速。
def test_continuation_pause_follows_the_cpu_share(tmp_path):
    from agent_py_agent.cli import gateway_loops as loops

    context, _home = _context(tmp_path, storage_migration_cpu_budget_percent=25, retention_scan_slice_ms=25)
    hints = loops._OwnerWakeHints(context)
    try:
        assert hints._continuation_pause is None
        hints.note_maintenance_tick(0.1, 0.1)
        assert hints._continuation_pause == pytest.approx(0.3)
        hints.note_maintenance_tick(0.001, 0.05)
        assert hints._continuation_pause == pytest.approx(0.025)
        hints.note_maintenance_tick(100.0, 1.0)
        assert hints._continuation_pause == pytest.approx(60.0)
        hints._continuation_share = 0.0
        hints.note_maintenance_tick(0.1, 0.1)
        assert hints._continuation_pause is None
    finally:
        hints.close()


# 函数用途: 验证积压续片判定只认"部分维护 + 有推进 + 某通道本片未完成且因预算用尽或在追赶轮次中"。
@pytest.mark.parametrize(("marker", "expected"), [
    ({"maintenance_partial": True, "storage_maintenance": {"lane_reports": {"runtime_history": BACKLOG_LANE}}}, True),
    ({"maintenance_partial": True, "storage_maintenance": {"lane_reports": {
        "runtime_history": {"complete": False, "catchup_rounds": 3}}}}, True),
    ({"maintenance_partial": True, "maintenance_partial_stalled": True,
      "storage_maintenance": {"lane_reports": {"runtime_history": BACKLOG_LANE}}}, False),
    ({"maintenance_partial": False, "storage_maintenance": {"lane_reports": {"runtime_history": BACKLOG_LANE}}}, False),
    ({"maintenance_partial": True, "storage_maintenance": {"lane_reports": {
        "runtime_history": {"complete": True, "deferred_reason": "budget_exhausted"}}}}, False),
    ({"maintenance_partial": True, "storage_maintenance": {"lane_reports": {
        "runtime_history": {"complete": False, "deferred_reason": "busy"}}}}, False),
    ({"maintenance_partial": True}, False),
    ({"maintenance_partial": True, "storage_maintenance": {"lane_reports": ["bad"]}}, False),
])
def test_backlog_continuation_requires_progress_and_a_budget_bound_lane(marker, expected):
    from agent_py_agent.cli import gateway_loops as loops

    assert loops._backlog_continuation(marker) is expected
