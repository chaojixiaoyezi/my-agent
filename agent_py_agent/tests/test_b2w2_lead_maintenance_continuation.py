"""积压的 owner 维护续片在积压通道游标前进时按 CPU 份额续拍；无推进、非积压或份额为 0 的部分维护仍按扫描间隔兜底（不自激）。"""
from __future__ import annotations

import json
import threading
import time
from collections import OrderedDict
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.scheduler.due_index import SchedulerDueIndex

BACKLOG_LANE = {"complete": False, "deferred_reason": "budget_exhausted", "items": 128}
OWNER = ("local", "main", "main")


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


# 函数用途: 构造一份部分维护标记（维护代次、停滞标记、runtime_history 通道回执与游标由参数给出）。
def _marker(*, epoch, stalled=False, lane=BACKLOG_LANE, cursor=None, partial=True, extra_lanes=None):
    now = time.time()
    return {
        "schema_generation": 1, "maintenance_epoch": epoch, "last_attempt_at": now,
        "maintenance_partial": partial, "maintenance_partial_stalled": stalled, "maintenance_partial_attempt_at": now,
        "storage_maintenance": {"schema_generation": 1, "maintenance_epoch": epoch,
                                "cursors": {"runtime_history": cursor or {"tool_operations_retire": 7},
                                            **{kind: value[1] for kind, value in (extra_lanes or {}).items()}},
                                "lane_reports": {"runtime_history": lane,
                                                 **{kind: value[0] for kind, value in (extra_lanes or {}).items()}}},
    }


# 函数用途: 写 base owner 的保留策略与给定的维护标记。
def _write_marker(home, marker):
    from agent_py_agent.agent.user_space.owner_maintenance import _maintenance_state_path

    owner = home.owner_home_dir
    owner.mkdir(parents=True, exist_ok=True)
    (owner / "retention.json").write_text(json.dumps({"maintenance_enabled": True,
                                                      "maintenance_interval_seconds": 86400}))
    path = _maintenance_state_path(owner)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(marker))


class _Controller:
    """维护控制器替身：每拍以新的维护代次写一次部分维护标记，积压通道游标是否前进由参数给出；记录拍数。"""

    def __init__(self, home, *, stalled, lane, advance):
        self._base_home = home
        self._priority = OrderedDict()
        self._startup_started_at = None
        self.ticks = 0
        self.reached = threading.Event()
        self._stalled, self._lane, self._advance = stalled, lane, advance

    # 函数用途: 记一拍并写下本拍结束时的维护标记（停滞标记取参数，模拟进度摘要每拍被无关游标改写而不置位）。
    def tick(self):
        self.ticks += 1
        cursor = {"tool_operations_retire": 128 * self.ticks if self._advance else 7}
        _write_marker(self._base_home, _marker(epoch=self.ticks, stalled=self._stalled, lane=self._lane,
                                               cursor=cursor))
        if self.ticks >= 5:
            self.reached.set()
        return {}


# LLM: 真实提示设施（timer、owner 活动索引、发现绑定）加真实 _run_hinted_controller 循环；只有维护控制器是替身。
# 函数用途: 跑循环直到达到 5 拍或观测窗口结束，返回拍数；无论成败都关闭循环与提示线程。
def _run_loop(tmp_path, *, window, stalled=False, lane=BACKLOG_LANE, advance=True, **config):
    from agent_py_agent.cli import gateway_loops as loops

    context, home = _context(tmp_path, **config)
    hints = loops._OwnerWakeHints(context)
    controller = _Controller(home, stalled=stalled, lane=lane, advance=advance)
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
#   pending 形状是无延后原因的未完成（影子周期刚切到删除模式的那一拍）。
# 函数用途: 验证积压通道游标逐拍前进的续片在扫描间隔之前连续续拍。
@pytest.mark.parametrize("lane", [BACKLOG_LANE, {"complete": False, "items": 64}], ids=["budget", "pending"])
def test_backlog_continuation_beats_again_before_the_scan_interval(tmp_path, lane):
    assert _run_loop(tmp_path, window=10.0, lane=lane) >= 5


# LLM: no_progress 是进度摘要每拍被无关游标改写、停滞标记永不置位、积压通道游标却原地不动的形状（bd3187a 在此自激）。
# 函数用途: 验证无推进、停滞、非积压原因（源变更重扫）与份额为 0 时仍只按扫描间隔兜底，不自激续拍。
@pytest.mark.parametrize("case", ["no_progress", "stalled", "source_changed", "share_zero"])
def test_partial_maintenance_without_backlog_progress_keeps_the_scan_interval(tmp_path, case):
    if case == "no_progress":
        ticks = _run_loop(tmp_path, window=1.5, advance=False)
    elif case == "stalled":
        ticks = _run_loop(tmp_path, window=1.5, stalled=True, advance=False)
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


# LLM: 直接驱动 _continuation_due：首次观察算一次推进；同一代次重读沿用同一决定；只有积压通道游标前进才加速，
#   其他通道游标变化、积压通道游标里只有时刻键或旧库改建事实回执（legacy_rebuild）变化都不算；标记不再部分维护或
#   owner 被遗忘时丢弃记录。
# 函数用途: 验证续片决定按 owner 与维护代次记账，不把同一推进算两次。
def test_continuation_decision_is_per_owner_epoch_and_counts_only_backlog_cursor_moves(tmp_path):
    from agent_py_agent.cli import gateway_loops as loops

    context, _home = _context(tmp_path)
    hints = loops._OwnerWakeHints(context)
    try:
        hints._continuation_pause = 0.5
        first = hints._continuation_due(OWNER, _marker(epoch=1), 100.0)
        assert first == pytest.approx(100.5)
        assert hints._continuation_due(OWNER, _marker(epoch=1), 130.0) == first
        assert hints._continuation_due(OWNER, _marker(epoch=2), 101.0) is None
        assert hints._continuation_due(OWNER, _marker(epoch=3, cursor={"tool_operations_retire": 9}),
                                       102.0) == pytest.approx(102.5)
        other = {"thread_index": ({"complete": True}, {"offset": 4})}
        assert hints._continuation_due(OWNER, _marker(epoch=4, cursor={"tool_operations_retire": 9},
                                                      extra_lanes=other), 103.0) is None
        other = {"thread_index": ({"complete": True}, {"offset": 5})}
        assert hints._continuation_due(OWNER, _marker(epoch=5, cursor={"tool_operations_retire": 9},
                                                      extra_lanes=other), 104.0) is None
        facts = {"reason": "lane_pending", "file_bytes": 585_000_000, "last_attempt_at": 1.0}
        moved = {"tool_operations_retire": 9, "legacy_rebuild": facts, "checked_at": 1.0}
        assert hints._continuation_due(OWNER, _marker(epoch=51, cursor=moved), 104.5) is None
        moved = {"tool_operations_retire": 9, "legacy_rebuild": {**facts, "file_bytes": 585_004_096,
                                                                 "last_attempt_at": 2.0}, "checked_at": 2.0}
        assert hints._continuation_due(OWNER, _marker(epoch=52, cursor=moved), 104.6) is None
        assert hints._continuation_due(OWNER, _marker(epoch=6, partial=False), 105.0) is None
        assert OWNER not in hints._continuation_seen
        hints._continuation_due(OWNER, _marker(epoch=7), 106.0)
        hints.forget_owner(OWNER)
        assert OWNER not in hints._continuation_seen
        legacy = _marker(epoch=8)
        del legacy["maintenance_epoch"]
        assert hints._continuation_due(OWNER, legacy, 107.0) is None
    finally:
        hints.close()


# 函数用途: 验证积压通道只认"本片未完成且因片预算用尽而停或无延后原因"，外部等待与损坏回执都不算。
@pytest.mark.parametrize(("reports", "expected"), [
    ({"runtime_history": BACKLOG_LANE}, {"runtime_history"}),
    ({"runtime_history": {"complete": False}}, {"runtime_history"}),
    ({"task_call_telemetry": {"complete": False, "deferred_reason": "byte_budget"},
      "thread_index": {"complete": False, "deferred_reason": "budget"}}, {"task_call_telemetry", "thread_index"}),
    ({"tool_outputs": {"complete": False, "deferred_reason": "tool_output_offset_pages"}}, {"tool_outputs"}),
    ({"tool_outputs": {"complete": False, "deferred_reason": "tool_output_index_compaction"}}, {"tool_outputs"}),
    ({"tool_outputs": {"complete": False, "deferred_reason": "projection_source_changed"}}, set()),
    ({"runtime_history": {"complete": True, "deferred_reason": "budget_exhausted"}}, set()),
    ({"runtime_history": {"complete": False, "deferred_reason": "busy"}}, set()),
    ({"runtime_history": {"complete": False, "deferred_reason": "foreground_headroom_low"}}, set()),
    ({"runtime_history": {"complete": False, "deferred_reason": {"bad": 1}}}, set()),
    ({"runtime_history": "bad"}, set()),
])
def test_backlog_lanes_are_budget_bound_incomplete_lanes(reports, expected):
    from agent_py_agent.cli import gateway_loops as loops

    cursors, backlog = loops._backlog_lanes({"storage_maintenance": {"lane_reports": reports,
                                                                     "cursors": {"runtime_history": {"a": 1}}}})
    assert backlog == expected
    assert cursors == {"runtime_history": '{"a": 1}'}
    assert loops._backlog_lanes({"storage_maintenance": {"lane_reports": ["bad"], "cursors": {}}}) == ({}, frozenset())
    assert loops._backlog_lanes({}) == ({}, frozenset())
