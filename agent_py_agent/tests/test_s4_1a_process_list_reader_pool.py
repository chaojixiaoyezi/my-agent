"""S4-1a：进程会话列表的冷读改由常驻读者池执行，不再每次读取新建线程。

S3 macOS 门（60 会话、3.14t）里网关每分钟新建约 1,600 个线程，其中约一半是列表冷读的读者线程
（`_bounded_list_read` 每次读取新建一个守护线程，读完即退出）。

锁定：
- 连续冷读复用同一个读者线程，不再每次新建。
- 读取在调用方上下文的副本里运行（与 3.14t 上新建线程继承上下文一致），读取里设置的上下文变量
  不留给同一读者的下一次读取，也不回流到调用方。
- 读者卡住时调用方仍按自己的期限离开；读者放行后照常复用。
- 读者内未归类的异常记一条告警（原先随线程退出打到 threading.excepthook）。
"""
from __future__ import annotations

import logging
import os
import threading
import time
from contextvars import ContextVar

import pytest

import agent_py_agent.agent.tooling.process_session_store as process_store_module
from agent_py_agent.agent.tooling.process_session_store import ProcessSessionStore
from agent_py_agent.tests.test_background_tick_cheap_checks import _age_path, _running

_PROBE: ContextVar[str | None] = ContextVar("s4_1a_probe", default=None)


@pytest.fixture(autouse=True)
def _isolated_module_caches():
    caches = (process_store_module._PROCESS_RECORDS_PROJECTION_CACHE, process_store_module._PROCESS_RECORD_FILES_CACHE)
    for cache in caches:
        cache.clear()
    yield
    for cache in caches:
        cache.clear()


def _store(tmp_path):
    store = ProcessSessionStore(tmp_path / "records")
    for index in range(3):
        store.write(_running(f"bg-{index}"))
    for path in store.root.glob("bg-*.json"):
        _age_path(path)
    return store


def _hot(store):
    # 目录始终在 2 秒信任窗口内：目录级投影不可命中，每次读取都走冷读。
    os.utime(store.root, None)


def _count_scans(monkeypatch, *, before=None):
    scans = []
    original = ProcessSessionStore._scan_records_projection

    def counting(self, **kwargs):
        scans.append((_PROBE.get(), threading.current_thread().name))
        if before is not None:
            before()
        return original(self, **kwargs)

    monkeypatch.setattr(ProcessSessionStore, "_scan_records_projection", counting)
    return scans


def _count_reader_starts(monkeypatch):
    started = []
    original = threading.Thread.start

    def counting(self):
        if self.name.startswith("process-session-list"):
            started.append(self.name)
        return original(self)

    monkeypatch.setattr(threading.Thread, "start", counting)
    return started


# (a1) 连续 41 次冷读，新建的读者线程不超过池的工位数（原先每次读取新建一个）。
#   调用方在读者收尾前就被唤醒，紧接着的下一次提交可能看不到空闲读者而多建一个，所以上界是工位数而不是 1。
def test_repeated_cold_reads_reuse_reader_threads(tmp_path, monkeypatch):
    store = _store(tmp_path)
    scans = _count_scans(monkeypatch)
    started = _count_reader_starts(monkeypatch)
    _hot(store)
    first = store.list_records()
    for _ in range(40):
        _hot(store)
        assert store.list_records() == first
    assert len(first[0]) == 3 and len(scans) == 41
    assert len(started) <= process_store_module._PROCESS_RECORDS_SCAN_READERS_COUNT, started
    assert all(name.startswith("process-session-list") for _probe, name in scans)


# (a2) 读取看得到调用方的上下文变量；读取里改的值既不留给下一次读取，也不回流到调用方。
def test_reader_runs_in_a_copy_of_the_caller_context(tmp_path, monkeypatch):
    store = _store(tmp_path)
    scans = _count_scans(monkeypatch, before=lambda: _PROBE.set("set-inside-reader"))
    token = _PROBE.set("caller")
    try:
        _hot(store)
        store.list_records()
        assert _PROBE.get() == "caller"
    finally:
        _PROBE.reset(token)
    _hot(store)
    store.list_records()
    assert [probe for probe, _name in scans] == ["caller", None]
    assert _PROBE.get() is None


# (a3) 读者卡住时调用方按自己的期限离开（提交不等读者）；放行后读者收尾，之后的冷读照常完成。
def test_stuck_reader_does_not_hold_the_caller_past_its_deadline(tmp_path, monkeypatch):
    store = _store(tmp_path)
    entered, release = threading.Event(), threading.Event()

    def gate():
        # 只卡第一次读取；之后的读取照常进行。
        if not entered.is_set():
            entered.set()
            assert release.wait(10)

    scans = _count_scans(monkeypatch, before=gate)
    _hot(store)
    started_at = time.monotonic()
    records, errors = store.list_records(max_ms=200)
    assert time.monotonic() - started_at < 2
    assert entered.is_set() and records == [] and errors
    release.set()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        _hot(store)
        records, errors = store.list_records()
        if len(records) == 3:
            break
        time.sleep(0.05)
    assert len(records) == 3 and errors == []
    assert len(scans) >= 2


# (a4) 读者里逃出的未归类异常记告警，调用方拿到不完整结果而不是悬挂。
def test_reader_escape_is_logged(tmp_path, monkeypatch, caplog):
    store = _store(tmp_path)

    def broken(self, **kwargs):
        raise KeyError("unclassified")

    monkeypatch.setattr(ProcessSessionStore, "_scan_records_projection", broken)
    _hot(store)
    with caplog.at_level(logging.WARNING, logger=process_store_module.__name__):
        records, errors = store.list_records(max_ms=2_000)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not any(
                "PROCESS_LIST_READER_FAILED" in record.getMessage() for record in caplog.records):
            time.sleep(0.01)
    assert records == [] and errors
    assert any("PROCESS_LIST_READER_FAILED KeyError" in record.getMessage() for record in caplog.records)
