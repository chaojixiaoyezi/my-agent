"""60-TUI P0-3/0.1/0.2 回归：已物化 queued 回执的对账快速路径、维护段按实际结束时刻重排，以及维护段整体搬离派发线程。

现场：59 条 queued 回执每 0.75 秒被重读、两到三次重算完整摘要、加锁重读请求文件，对账段单次 55-73 秒；
投影/对账段串行跑在派发线程上，任何一段卡住派发就停。
"""

from __future__ import annotations

import os
import threading
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import input_delivery_service as delivery
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.request_owner_binding import REQUEST_OWNER_KEY
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.cli import gateway_loops


@pytest.fixture(autouse=True)
def _clean_caches():
    with delivery._QUEUED_MATERIALIZED_LOCK:
        delivery._QUEUED_MATERIALIZED_CACHE.clear()
    with kept_files.writable_process_scope(False):
        yield
    with delivery._QUEUED_MATERIALIZED_LOCK:
        delivery._QUEUED_MATERIALIZED_CACHE.clear()


def _prepared(request_id: str) -> dict:
    owner = {"provider": "local", "owner_kind": "main", "owner_id": "main"}
    return {
        "id": request_id,
        "request_id": request_id,
        "kind": "ask",
        "goal": "queued reconcile test",
        "user_id": "local-agent",
        REQUEST_OWNER_KEY: dict(owner),
        "owner_id": "main",
        "metadata": {"client_input_digest": f"digest-{request_id}", REQUEST_OWNER_KEY: dict(owner)},
    }


def _queued_receipt_with_processing_request(tmp_path, request_id: str):
    paths = gateway_paths_from_root((tmp_path / "gateway").resolve())
    prepared = _prepared(request_id)
    receipt = delivery.GatewayInputReceipt(
        request_id=request_id,
        client_input_digest=f"digest-{request_id}",
        client_message_id=f"msg-{request_id}",
        state="queued",
        prepared_request=prepared,
        prepared_payload_digest=delivery._prepared_payload_digest(prepared),
        guidance_dedupe_key=f"dedupe-{request_id}",
        updated_at=100.0,
    )
    receipt_path = paths.root / "input_receipts" / f"{request_id}.json"
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    write_json_file_atomic(receipt_path, receipt.to_dict())
    paths.processing.mkdir(parents=True, exist_ok=True)
    request_path = paths.processing / f"{request_id}.json"
    write_json_file_atomic(request_path, prepared)
    old = time.time() - 3600
    for path in (receipt_path, request_path):
        os.utime(path, (old, old))
    return paths, receipt_path, request_path


def _summary() -> dict:
    return dict.fromkeys(("checked", "queued", "consumed", "terminal_unknown", "errors", "terminal_unknown_errors", "deferred_busy"), 0)


def test_unchanged_materialized_queued_receipt_skips_reread_and_digest(tmp_path, monkeypatch):
    paths, receipt_path, _request = _queued_receipt_with_processing_request(tmp_path, "gwreq-msg-fast-1")
    first = _summary()
    delivery._reconcile_receipt_path(paths, SimpleNamespace(), receipt_path, first)
    assert first["checked"] == 1 and first["queued"] == 1

    reads, digests = [], []
    real_read, real_digest = delivery.read_gateway_input_receipt, delivery._prepared_payload_digest
    monkeypatch.setattr(delivery, "read_gateway_input_receipt",
                        lambda *a, **k: reads.append(a) or real_read(*a, **k))
    monkeypatch.setattr(delivery, "_prepared_payload_digest",
                        lambda payload: digests.append(1) or real_digest(payload))
    for _ in range(3):
        again = _summary()
        delivery._reconcile_receipt_path(paths, SimpleNamespace(), receipt_path, again)
        assert again["checked"] == 1 and again["queued"] == 1
    assert reads == [] and digests == [], "未变化的已物化 queued 回执不得再重读或重算摘要"


def test_changed_request_file_falls_back_to_full_validation(tmp_path, monkeypatch):
    paths, receipt_path, request_path = _queued_receipt_with_processing_request(tmp_path, "gwreq-msg-fast-2")
    delivery._reconcile_receipt_path(paths, SimpleNamespace(), receipt_path, _summary())

    write_json_file_atomic(request_path, _prepared("gwreq-msg-fast-2"))
    reads = []
    real_read = delivery.read_gateway_input_receipt
    monkeypatch.setattr(delivery, "read_gateway_input_receipt",
                        lambda *a, **k: reads.append(a) or real_read(*a, **k))
    summary = _summary()
    delivery._reconcile_receipt_path(paths, SimpleNamespace(), receipt_path, summary)
    assert len(reads) == 1, "请求文件一变就必须回到完整核对路径"
    assert summary["queued"] == 1


def test_request_leaving_hot_area_misses_cache(tmp_path):
    paths, receipt_path, request_path = _queued_receipt_with_processing_request(tmp_path, "gwreq-msg-fast-3")
    delivery._reconcile_receipt_path(paths, SimpleNamespace(), receipt_path, _summary())
    version = delivery._json_file_version(receipt_path.stat())
    assert delivery._cached_queued_materialized(str(receipt_path), version) is not None
    request_path.unlink()
    assert delivery._cached_queued_materialized(str(receipt_path), version) is None


def test_fresh_files_are_not_cached(tmp_path):
    paths, receipt_path, request_path = _queued_receipt_with_processing_request(tmp_path, "gwreq-msg-fast-4")
    now = time.time()
    os.utime(request_path, (now, now))
    delivery._reconcile_receipt_path(paths, SimpleNamespace(), receipt_path, _summary())
    version = delivery._json_file_version(receipt_path.stat())
    assert delivery._cached_queued_materialized(str(receipt_path), version) is None


# 函数用途: 把热区两个目录与回执、请求文件都调到“足够老”，模拟稳态。
def _age_hot_area(paths, *files):
    old = time.time() - 3600
    for folder in (paths.inbox, paths.processing):
        folder.mkdir(parents=True, exist_ok=True)
    for path in (*files, paths.inbox, paths.processing):
        os.utime(path, (old, old))


# 函数用途: 统计一段代码里 os.stat / Path.stat 落到哪些路径。
def _count_stats(monkeypatch):
    seen = []
    real_stat = os.stat

    def counting(path, *args, **kwargs):
        seen.append(str(path))
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", counting)
    return seen


def test_unchanged_receipt_takes_exactly_one_stat_per_pass(tmp_path, monkeypatch):
    """0a：未变的已物化 queued 回执在一轮对账里只 stat 回执自己一次——不 stat 请求文件、不确认、不读。"""
    paths, receipt_path, request_path = _queued_receipt_with_processing_request(tmp_path, "gwreq-msg-fast-5")
    _age_hot_area(paths, receipt_path, request_path)
    delivery._reconcile_receipt_path(paths, SimpleNamespace(), receipt_path, _summary(),
                                     hot_stamp=delivery._hot_area_stamp(paths))
    _age_hot_area(paths)  # 完整路径可能在 processing/ 建了锁 sidecar：稳态下目录再次变老
    hot = delivery._hot_area_stamp(paths)
    assert hot is not None
    delivery._reconcile_receipt_path(paths, SimpleNamespace(), receipt_path, _summary(), hot_stamp=hot)
    seen = _count_stats(monkeypatch)
    summary = _summary()
    observed = delivery._receipt_stat(receipt_path)
    cached = delivery._reconcile_receipt_path(paths, SimpleNamespace(), receipt_path, summary,
                                              observed=observed, hot_stamp=delivery._hot_area_stamp(paths))
    receipt_stats = [path for path in seen if path == str(receipt_path)]
    request_stats = [path for path in seen if path == str(request_path)]
    assert cached is True and summary["queued"] == 1
    assert len(receipt_stats) == 1 and request_stats == [], seen


def test_hot_area_change_rechecks_the_request_file_and_refreshes(tmp_path, monkeypatch):
    paths, receipt_path, request_path = _queued_receipt_with_processing_request(tmp_path, "gwreq-msg-fast-6")
    _age_hot_area(paths, receipt_path, request_path)
    delivery._reconcile_receipt_path(paths, SimpleNamespace(), receipt_path, _summary(),
                                     hot_stamp=delivery._hot_area_stamp(paths))
    (paths.inbox / "other.json").write_text("{}", encoding="utf-8")
    _age_hot_area(paths)
    changed = delivery._hot_area_stamp(paths)
    seen = _count_stats(monkeypatch)
    version = delivery._json_file_version(receipt_path.stat())
    assert delivery._cached_queued_materialized(str(receipt_path), version, changed) is not None
    assert seen.count(str(request_path)) == 1, "热区变过：回落 stat 请求文件"
    seen.clear()
    assert delivery._cached_queued_materialized(str(receipt_path), version, changed) is not None
    assert seen.count(str(request_path)) == 0, "复核通过后记下本轮热区指纹，下一轮又只花回执那一次 stat"
    request_path.unlink()
    _age_hot_area(paths)
    assert delivery._cached_queued_materialized(str(receipt_path), version, delivery._hot_area_stamp(paths)) is None


def test_fresh_hot_area_has_no_trusted_stamp(tmp_path):
    paths, _receipt, _request = _queued_receipt_with_processing_request(tmp_path, "gwreq-msg-fast-7")
    paths.inbox.mkdir(parents=True, exist_ok=True)
    assert delivery._hot_area_stamp(paths) is None, "刚变过的热区目录不可信，不能省掉请求文件 stat"


def test_cached_evidence_is_bound_to_the_read_file_version(tmp_path, monkeypatch):
    """证据绑定读出回执的那个打开文件：记录前回执被换成别的内容就不缓存。"""
    paths, receipt_path, request_path = _queued_receipt_with_processing_request(tmp_path, "gwreq-msg-fast-8")
    _age_hot_area(paths, receipt_path, request_path)
    real_read = delivery._read_json_dict_unlocked_report

    def swapped(path):
        payload, readable, raw, opened = real_read(path)
        return {**payload, "client_message_id": "someone-else"}, readable, raw, opened

    monkeypatch.setattr(delivery, "_read_json_dict_unlocked_report", swapped)
    delivery._reconcile_receipt_path(paths, SimpleNamespace(), receipt_path, _summary())
    assert delivery._cached_queued_materialized(
        str(receipt_path), delivery._json_file_version(receipt_path.stat())) is None


def test_cache_is_bounded_by_bytes(tmp_path, monkeypatch):
    monkeypatch.setattr(delivery, "_QUEUED_MATERIALIZED_MAX_BYTES", 3000)
    remembered = []
    for index in range(4):
        paths, receipt_path, request_path = _queued_receipt_with_processing_request(tmp_path / str(index),
                                                                                  f"gwreq-msg-bytes-{index}")
        _age_hot_area(paths, receipt_path, request_path)
        delivery._reconcile_receipt_path(paths, SimpleNamespace(), receipt_path, _summary())
        remembered.append(str(receipt_path))
    with delivery._QUEUED_MATERIALIZED_LOCK:
        keys = list(delivery._QUEUED_MATERIALIZED_CACHE)
        total = sum(entry.size_bytes for entry in delivery._QUEUED_MATERIALIZED_CACHE.values())
        assert total == delivery._QueuedMaterializedBytes.total <= 3000
    assert keys and keys == remembered[-len(keys):] and len(keys) < 4, "按最久未用淘汰到字节上限以内"


def test_maintenance_segments_reschedule_from_finish_time(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(gateway_loops, "time", SimpleNamespace(monotonic=lambda: clock[0], time=time.time))
    dispatcher = object.__new__(gateway_loops._RequestDispatcher)
    dispatcher._recover_throttle = SimpleNamespace(due=lambda: False)
    dispatcher._closing_deadline_once = lambda: None
    dispatcher._redispatch_if_inbox_changed = lambda: 0
    dispatcher._commit_background_segment = lambda operation, watermark: operation()
    dispatcher._next_control_retention_at = float("inf")
    dispatcher._next_terminal_projection_at = 0.0
    dispatcher._next_input_reconcile_at = 0.0
    dispatcher._projection_backoff = gateway_loops.LoopErrorBackoff()
    dispatcher._reconcile_backoff = gateway_loops.LoopErrorBackoff()
    dispatcher._projection_idle_delay = lambda: 0.0

    def slow_projection():
        clock[0] += 60.0

    def slow_reconcile():
        clock[0] += 70.0

    dispatcher._project_terminals_once = slow_projection
    dispatcher._reconcile_inputs_once = slow_reconcile
    dispatcher._run_maintenance_segments()
    assert dispatcher._next_terminal_projection_at == pytest.approx(1060.75)
    assert dispatcher._next_input_reconcile_at == pytest.approx(1130.75)


SEGMENTS = ("closing", "retention", "recovery", "projection", "reconcile")


# 函数用途: 等到条件成立或超时失败。
def _wait_until(predicate, message, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError(message)


# 函数用途: 用真实 tick/车道/段跑法、可挂起的假维护段组一个派发者。
def _lane_dispatcher(tmp_path, monkeypatch, held):
    from agent_py_agent.tests.test_gateway_dispatcher_resilience import _stub_dispatcher

    paths = gateway_paths_from_root((tmp_path / "gateway").resolve())
    dispatcher = _stub_dispatcher(paths, [], threading.Event())
    dispatcher._commit_background_segment = lambda operation, watermark: operation()
    dispatcher._recover_throttle = SimpleNamespace(due=lambda: True, defer=lambda _seconds: None, remaining=lambda: 0.0)
    dispatcher._projection_idle_delay = lambda: 0.0
    monkeypatch.setattr(gateway_loops, "dispatch_pending_requests", lambda *args, **kwargs: 0)
    runs = dict.fromkeys(SEGMENTS, 0)
    threads = {name: set() for name in SEGMENTS}
    release = threading.Event()

    def segment(name):
        def run(**_kwargs):
            runs[name] += 1
            threads[name].add(threading.current_thread().name)
            if name in held:
                release.wait(10)
        return run

    dispatcher._closing_deadline_once = segment("closing")
    dispatcher._retain_control_operations_once = segment("retention")
    dispatcher._recover_once = segment("recovery")
    dispatcher._project_terminals_once = segment("projection")
    dispatcher._reconcile_inputs_once = segment("reconcile")
    dispatcher.maintenance_lanes = gateway_loops._DispatcherMaintenanceLanes(dispatcher)
    return dispatcher, runs, threads, release


@pytest.mark.parametrize("held", [(name,) for name in SEGMENTS] + [SEGMENTS], ids=[*SEGMENTS, "all"])
def test_held_maintenance_segment_never_stalls_dispatch_or_other_lanes(tmp_path, monkeypatch, held):
    dispatcher, runs, threads, release = _lane_dispatcher(tmp_path, monkeypatch, held)
    dispatcher.maintenance_lanes.start()
    try:
        _wait_until(lambda: all(runs[name] >= 1 for name in held), "被挂起的段应已在车道上进入")
        for _ in range(20):
            started = time.monotonic()
            dispatcher.tick()
            assert time.monotonic() - started < 0.5, "维护段挂起时派发 tick 不得被拖住"
        free = [name for name in SEGMENTS if name not in held]
        before = dict(runs)
        _wait_until(lambda: all(runs[name] > before[name] for name in free), "其余车道应继续推进")
        assert all(runs[name] == 1 for name in held), "挂起段只占住自己的车道"
        lane_threads = {thread for name in SEGMENTS for thread in threads[name]}
        assert lane_threads and all(thread.startswith("gateway-lane-") for thread in lane_threads)
    finally:
        release.set()
        dispatcher.maintenance_lanes.stop(5.0)
    assert not any(thread.is_alive() for thread in dispatcher.maintenance_lanes._threads)


def test_lane_start_failure_keeps_segments_inline(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts import loop_threads

    dispatcher, runs, threads, _release = _lane_dispatcher(tmp_path, monkeypatch, held=())
    dispatcher._redispatch_if_inbox_changed = lambda: 0

    class _FlakyThread(threading.Thread):
        starts = 0

        def start(self):
            type(self).starts += 1
            if type(self).starts == 3:
                raise RuntimeError("can't start new thread")
            super().start()

    monkeypatch.setattr(loop_threads, "threading", SimpleNamespace(Thread=_FlakyThread))
    started = gateway_loops._start_dispatcher_maintenance_lanes(dispatcher)
    try:
        assert started is None
        lanes = dispatcher.maintenance_lanes
        assert lanes.running is False and len(lanes._threads) == 2
        assert not any(thread.is_alive() for thread in lanes._threads), "已起的车道要撤回"
        dispatcher._run_maintenance_segments()
        assert threading.current_thread().name in threads["closing"], "车道没起来时维护段仍在 tick 内联执行"
    finally:
        if started is not None:
            started.stop(5.0)
        dispatcher.maintenance_lanes.stop(5.0)
    assert not [thread.name for thread in threading.enumerate() if thread.name.startswith("gateway-lane-")]


def test_request_loop_starts_lanes_before_dispatch_and_stops_them_after(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts.loop_health import loop_health

    events, stop = [], threading.Event()

    class _Lanes:
        def start(self):
            events.append("start")

        def stop(self, timeout):
            events.append(("stop", timeout))

    class _Dispatcher:
        maintenance_lanes = _Lanes()
        tick_failed = False
        backoff = gateway_loops.LoopErrorBackoff()

        def tick(self):
            events.append("tick")
            stop.set()
            return 0

        def shutdown(self):
            events.append("shutdown")

    monkeypatch.setattr(gateway_loops, "_RequestDispatcher", lambda context, paths: _Dispatcher())
    monkeypatch.setattr(gateway_loops, "_start_lock_sidecar_sweeper", lambda *args: None)
    loop_health.reset()
    try:
        gateway_loops._gateway_request_loop(
            SimpleNamespace(agent=None), gateway_paths_from_root((tmp_path / "gateway").resolve()), stop)
    finally:
        loop_health.reset()
    assert events == ["start", "tick", ("stop", gateway_loops._MAINTENANCE_LANE_JOIN_SECONDS), "shutdown"]


def test_lane_segments_keep_the_dispatch_segment_field_clean(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts.loop_health import loop_health

    dispatcher, runs, _threads, release = _lane_dispatcher(tmp_path, monkeypatch, held=("projection",))
    loop_health.reset()
    dispatcher.maintenance_lanes.start()
    try:
        _wait_until(lambda: runs["projection"] >= 1, "投影段应已进入")
        snapshot = loop_health.snapshot()
        assert snapshot["dispatch_segment"] == ""
        assert "gateway_terminal_projection.iteration" in snapshot["maintenance_lane_inflight_ms"]
    finally:
        release.set()
        dispatcher.maintenance_lanes.stop(5.0)
        loop_health.reset()
