"""S1-6（V2-W11）：单进程输入对账主路径分阶段计时；慢片沿既有慢日志阈值带出 stages=，各阶段之和等于整片耗时。"""
from __future__ import annotations

import logging
import re
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.gateway_parts import input_delivery_service as inputs
from agent_py_agent.agent.gateway_parts import io as gateway_io
from agent_py_agent.agent.gateway_parts import loop_health
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.cli import gateway_loops

_SLOW_LINE = re.compile(r"GATEWAY_DISPATCH_SEGMENT_SLOW segment=(\S+) elapsed_ms=(\d+) stages=(\S+)")


class _Clock:
    """只替换 monotonic；其余 time 属性仍取真实模块。"""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def __getattr__(self, name):
        return getattr(time, name)


def _dispatcher(tmp_path):
    dispatcher = object.__new__(gateway_loops._RequestDispatcher)
    dispatcher._commit_background_segment = lambda operation, watermark: operation()
    dispatcher.paths = gateway_paths_from_root((tmp_path / "gateway").resolve())
    dispatcher.paths.inbox.mkdir(parents=True, exist_ok=True)
    dispatcher.bootstrap_agent = SimpleNamespace(config=SimpleNamespace(retention_scan_slice_ms=10_000))
    dispatcher._admission_gate = None
    dispatcher.context = None
    dispatcher._reconcile_backoff = gateway_loops.LoopErrorBackoff()
    return dispatcher


def _staged_slice(monkeypatch, dispatcher, *, scan, settle, ack, cursor, rows=2):
    """真实单进程对账循环；每个阶段的外部调用按给定秒数推进假时钟，返回本片的对账摘要。"""
    clock = _Clock()
    for module in (gateway_loops, loop_health, inputs, gateway_io, json_io):
        monkeypatch.setattr(module, "time", clock)
    receipt_dir = dispatcher.paths.root / "input_receipts"
    receipt_dir.mkdir(parents=True, exist_ok=True)
    page = tuple(receipt_dir / f"req-{index}.json" for index in range(rows))
    for path in page:
        path.write_text("{}", encoding="utf-8")
    summaries = []

    def advance(seconds, value=None):
        clock.now += seconds
        return value

    monkeypatch.setattr(inputs, "_reconcile_receipt_paths", lambda _paths, *, limit: advance(scan, page))

    def reconcile_row(_paths, _agent, _path, summary, **_kwargs):
        summary["checked"] += 1
        summary["consumed"] += 1
        summaries.append(summary)
        return advance(settle, False)

    monkeypatch.setattr(inputs, "_reconcile_receipt_path", reconcile_row)
    monkeypatch.setattr(inputs, "_ack_reconciled_receipt", lambda *_args, **_kwargs: advance(ack))
    monkeypatch.setattr(inputs, "_commit_reconcile_cursor", lambda *_args, **_kwargs: advance(cursor))
    return summaries


def test_slow_single_process_slice_logs_stages_that_sum_to_the_slice(tmp_path, monkeypatch, caplog):
    dispatcher = _dispatcher(tmp_path)
    dispatcher.bootstrap_agent.config.retention_scan_slice_entries = 2  # 一页正好装满，才有写游标这一段
    summaries = _staged_slice(monkeypatch, dispatcher, scan=0.40, settle=0.30, ack=0.10, cursor=0.20)
    with caplog.at_level(logging.WARNING, logger=gateway_loops.__name__):
        dispatcher._reconcile_lane_step()
    lines = [match for record in caplog.records if (match := _SLOW_LINE.search(record.getMessage()))]
    assert len(lines) == 1
    segment, elapsed, raw = lines[0].groups()
    stages = {name: int(ms) for name, ms in (item.split(":") for item in raw.split(","))}
    assert segment == "gateway_input_reconcile.iteration" and int(elapsed) == 1400
    assert stages == {"candidates": 400, "settle": 600, "ack": 200, "cursor": 200}
    assert abs(sum(stages.values()) - int(elapsed)) <= 0.05 * int(elapsed)
    # 计时不改对账语义：两条都已结算并确认，摘要无错误。
    assert summaries and summaries[-1]["checked"] == 2 and summaries[-1]["errors"] == 0


def test_fast_slice_stays_quiet_and_timing_outside_a_segment_is_a_no_op(tmp_path, monkeypatch, caplog):
    dispatcher = _dispatcher(tmp_path)
    _staged_slice(monkeypatch, dispatcher, scan=0.05, settle=0.05, ack=0.05, cursor=0.05)
    with caplog.at_level(logging.WARNING, logger=gateway_loops.__name__):
        dispatcher._reconcile_lane_step()
        # 段守卫之外直接调用：阶段计时不做任何记录，返回同样的摘要。
        summary = inputs.reconcile_gateway_input_receipts(dispatcher.paths, None, limit=64)
    assert not [record for record in caplog.records if _SLOW_LINE.search(record.getMessage())]
    assert summary["checked"] == 2 and summary["errors"] == 0


@pytest.mark.parametrize("failing", ["_reconcile_receipt_paths", "_commit_reconcile_cursor"])
def test_stage_timing_keeps_the_original_errors(tmp_path, monkeypatch, failing):
    dispatcher = _dispatcher(tmp_path)
    _staged_slice(monkeypatch, dispatcher, scan=0.0, settle=0.0, ack=0.0, cursor=0.0)

    def broken(*_args, **_kwargs):
        raise OSError("disk unavailable")

    monkeypatch.setattr(inputs, failing, broken)
    summary = inputs.reconcile_gateway_input_receipts(dispatcher.paths, None, limit=2)
    stage = "discovery" if failing == "_reconcile_receipt_paths" else "cursor_commit"
    assert summary["last_error"]["stage"] == stage
