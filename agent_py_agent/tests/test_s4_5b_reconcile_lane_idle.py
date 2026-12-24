"""S4-5b：输入对账车道的空载证明与本进程唤醒。

空载诊断里 input-reconciler 车道无客户端时每 0.75 s 仍跑一整轮（约 500 lstat + 125 open/s，加同量 fstat），
是空载 syscall 的最大来源。

锁定：
- RecoveryPendingIndex.settled：有待核行、发现页未到 EOF、或目录在最近一次完整发现扫描后有变化，都不是空载；
- 本进程回执写前登记（record_canonical_change）唤醒已登记的钩子，注销后不再唤醒，终态类别不串门；
- 对账车道一步：本片没有待核回执且回执域证明追平时返回 LaneIdle，否则（含拿不到摘要、证明失败）按有活处理；
- 车道空载退避中，本进程写入回执立即唤醒下一步。
"""
from __future__ import annotations

import json
import threading
import time

import pytest

from agent_py_agent.agent.gateway_parts import recovery_pending_index as pending
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.cli import gateway_loops
from agent_py_agent.cli.gateway_loop_backoff import IdleBackoff, LaneIdle

KEPT_VIEW = False


@pytest.fixture(autouse=True)
def _legacy_disk_layout():
    with kept_files.writable_process_scope(False):
        yield


def _receipt(directory, name):
    path = directory / f"{name}.json"
    path.write_text(json.dumps({"id": name}), encoding="utf-8")
    return path


def _discover(index, directory):
    # 发现页读完全部名字后还要再翻一页才确认 EOF（游标清空、记下本轮目录戳）。
    for _ in range(2):
        index.refresh("receipt", directory)


def test_settled_requires_drained_pending_and_unchanged_directory(tmp_path):
    directory = tmp_path / "input_receipts"
    directory.mkdir()
    index = pending.RecoveryPendingIndex(tmp_path)
    pending.record_canonical_change(directory / "one.json")
    _receipt(directory, "one")
    index.refresh("receipt", directory)
    assert not index.settled("receipt", directory), "发现页未到 EOF，且有待核行"
    index.refresh("receipt", directory)
    assert not index.settled("receipt", directory), "有待核行"
    (key, version), = index.page("receipt")
    assert index.acknowledge("receipt", key, version, pending.projection_file_stamp(directory / "one.json"))
    assert index.settled("receipt", directory), "已追平且目录自完整扫描后未变"
    pending.record_canonical_change(directory / "two.json")
    _receipt(directory, "two")
    assert not index.settled("receipt", directory), "完整扫描之后经写前登记的新增立即待核"
    (key, version), = index.page("receipt")
    index.acknowledge("receipt", key, version, pending.projection_file_stamp(directory / "two.json"))
    assert index.settled("receipt", directory)
    # R5-D：未经写前登记的同目录新增不再每次目录变化都重扫全目录，由整点全量扫描兜底发现。
    _receipt(directory, "three")
    assert index.settled("receipt", directory), "未登记的同目录新增留给整点全量扫描"
    with index.connect() as db:
        db.execute("UPDATE meta SET value=? WHERE key='scan_after_receipt'", (str(time.time() - 1.0),))
    _discover(index, directory)
    assert not index.settled("receipt", directory), "整点全量扫描发现的回执待核"
    (key, version), = index.page("receipt")
    index.acknowledge("receipt", key, version, pending.projection_file_stamp(directory / "three.json"))
    assert index.settled("receipt", directory)
    assert not index.settled("receipt", tmp_path / "missing"), "目录缺失不能当作已追平"


def test_change_waker_fires_for_its_root_and_kind_only(tmp_path):
    calls = []
    unregister = pending.register_recovery_change_waker(tmp_path, "receipt", lambda: calls.append("receipt"))
    try:
        pending.record_canonical_change(tmp_path / "input_receipts" / "one.json")
        assert calls == ["receipt"]
        (tmp_path / "requests" / "terminal").mkdir(parents=True)
        pending.record_canonical_change(tmp_path / "requests" / "terminal" / "done.json")
        other = tmp_path / "other"
        other.mkdir()
        pending.record_canonical_change(other / "input_receipts" / "x.json")
        assert calls == ["receipt"], "终态类别与其它根目录不唤醒"
    finally:
        unregister()
    unregister()
    pending.record_canonical_change(tmp_path / "input_receipts" / "two.json")
    assert calls == ["receipt"], "注销后不再唤醒"


def _dispatcher(tmp_path, summaries):
    dispatcher = object.__new__(gateway_loops._RequestDispatcher)
    dispatcher.paths = gateway_paths_from_root((tmp_path / "gateway").resolve())
    dispatcher.bootstrap_agent = None
    dispatcher._reconcile_backoff = gateway_loops.LoopErrorBackoff()
    dispatcher._commit_background_segment = lambda operation, watermark: operation()
    feed = iter(summaries)
    dispatcher._reconcile_inputs_once = lambda **_kwargs: next(feed)
    return dispatcher


def _summary(**overrides):
    row = {"checked": 0, "consumed": 0, "queued": 0, "terminal_unknown": 0, "errors": 0,
           "terminal_unknown_errors": 0, "quarantined": 3, "deferred_busy": 0, "yielded": False}
    row.update(overrides)
    return row


def test_reconcile_lane_idles_only_with_a_settled_receipt_domain(tmp_path):
    dispatcher = _dispatcher(tmp_path, [
        _summary(), _summary(checked=2), _summary(deferred_busy=1), _summary(yielded=True), None, _summary(),
        _summary(),
    ])
    settled = iter([True, True, False])
    dispatcher._receipt_domain_settled = lambda: next(settled)
    assert isinstance(dispatcher._reconcile_lane_step(), LaneIdle), "无待核且域已追平（隔离行不算到期）"
    for reason in ("看过回执", "忙锁延期", "为派发让路", "协调路径拿不到摘要"):
        result = dispatcher._reconcile_lane_step()
        assert not isinstance(result, LaneIdle) and result == 0.75, reason
    assert isinstance(dispatcher._reconcile_lane_step(), LaneIdle)
    assert not isinstance(dispatcher._reconcile_lane_step(), LaneIdle), "域未追平"


def test_receipt_domain_proof_failure_is_not_idle(tmp_path, monkeypatch):
    dispatcher = _dispatcher(tmp_path, [])
    assert dispatcher._receipt_domain_settled(), "回执目录不存在：域为空"
    (dispatcher.paths.root / "input_receipts").mkdir(parents=True)

    def broken(self, kind, directory):
        raise pending.ProjectionReadUnavailableError("busy")

    monkeypatch.setattr(pending.RecoveryPendingIndex, "settled", broken)
    assert not dispatcher._receipt_domain_settled()


def test_in_process_receipt_write_wakes_backed_off_reconcile_lane(tmp_path, monkeypatch):
    paths = gateway_paths_from_root((tmp_path / "gateway").resolve())
    paths.root.mkdir(parents=True)
    lanes = gateway_loops._DispatcherMaintenanceLanes(type("D", (), {"paths": paths})())
    monkeypatch.setattr(IdleBackoff, "next_wait", lambda self, idle: 30.0)
    steps = []
    first = threading.Event()

    def step():
        steps.append(time.monotonic())
        first.set()
        return LaneIdle(0.75)

    worker = threading.Thread(target=lanes._run, args=(gateway_loops._RECONCILE_SITE, step), daemon=True)
    worker.start()
    try:
        assert first.wait(5)
        time.sleep(0.4)
        written = time.monotonic()
        pending.record_canonical_change(paths.root / "input_receipts" / "fresh.json")
        deadline = time.monotonic() + 5
        while len(steps) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(steps) >= 2, "写前登记应唤醒退避中的对账车道"
        assert steps[1] - written < 2.0
    finally:
        lanes.stop(5)
        worker.join(5)
    assert not worker.is_alive()
    assert not pending._CHANGE_WAKERS.get((str(paths.root), "receipt")), "车道退出后注销唤醒钩子"
