"""G205 监控长稳与重启不漏不重测试（仓库留存 90 秒以内精简版）。

通过真实 Gateway 子进程 + 本地回环假模型 + 本地回环假飞书验证：
- 多飞书用户错峰每分钟监控在网关重启期间不漏、不重送；
- 中途改间隔（120s）、停掉监控、动态新建监控、带 run_timeout_seconds 的监控均按新规则生效；
- 同期有并发提问时不影响监控按时送达。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from agent_py_agent.tests.support.g205_monitor_soak import SoakConfig, run_monitor_soak

pytestmark = pytest.mark.slow


def test_monitors_survive_restart_and_live_mutations_compact(tmp_path: Path) -> None:
    """精简版（90 秒以内）：4 位飞书用户共 8 个监控 + 1 位并发提问用户，中途改间隔/停用/新建并重启 1 次。"""
    full_mode = os.environ.get("G205_FULL_SOAK", "").strip() == "1"
    if full_mode:
        cfg = SoakConfig(
            label="full_12m",
            feishu_user_count=25,
            monitors_per_user=2,
            chatter_user_count=5,
            duration_seconds=720.0,
            update_at_seconds=120.0,
            pause_at_seconds=180.0,
            graceful_restart_at_seconds=240.0,
            create_at_seconds=360.0,
            kill9_restart_at_seconds=480.0,
            chatter_interval_seconds=10.0,
            first_round_lead_seconds=10.0,
            stagger_span_seconds=58.0,
        )
    else:
        cfg = SoakConfig(
            label="compact_90s",
            feishu_user_count=4,
            monitors_per_user=2,
            chatter_user_count=1,
            duration_seconds=80.0,
            update_at_seconds=18.0,
            pause_at_seconds=22.0,
            graceful_restart_at_seconds=30.0,
            create_at_seconds=14.0,
            kill9_restart_at_seconds=None,
            chatter_interval_seconds=10.0,
            first_round_lead_seconds=6.0,
            stagger_span_seconds=10.0,
        )

    metrics = run_monitor_soak(tmp_path, cfg)

    assert metrics["expected_rounds"] > 0, f"未产生应到轮次: {metrics}"
    assert metrics["missed_rounds"] == 0, f"存在漏跑轮次: {metrics}"
    assert metrics["duplicate_runs"] == 0, f"存在重复运行轮次: {metrics}"
    assert metrics["duplicate_deliveries"] == 0, f"存在重复送达: {metrics}"
    assert metrics["unique_deliveries"] == metrics["actual_runs"], (
        f"送达数与运行数不一致: {metrics}"
    )
    assert not metrics["pause_violations"], f"停掉的监控仍在响: {metrics['pause_violations']}"
    assert not metrics["update_violations"], f"改间隔后未按 120s 执行: {metrics['update_violations']}"
    assert not metrics["timeout_violations"], f"带每轮最长时间的监控缺少截止时间: {metrics['timeout_violations']}"
    assert not metrics["create_violations"], f"中途新建的监控未执行: {metrics['create_violations']}"
    assert metrics["chatter"]["ok"] >= 1, f"并发提问未成功: {metrics['chatter']}"
