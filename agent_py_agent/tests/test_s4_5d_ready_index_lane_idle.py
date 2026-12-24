"""S4-5d：就绪索引车道的空载证明与唤醒。

空载诊断里 gateway-lane-ready-index 每 0.6–0.8 s 跑一步，即使无事也要打开一次只读投影（约 100 次 Python 文件系统调用），
约 146 次/s；派发线程每 30 s 还因审计到期、车道没跟上而每拍重扫一阵。

锁定：
- reconcile_ready_slice 只在“无脏行、无陈旧提示、发现已覆盖当前目录戳、审计未到期”（快路径）或慢路径到尾且本片无改动时
  报告 on_settled(下一次审计时刻)；返回值语义不变；
- 车道一步在证明成立且非协调路径时返回 LaneIdle，下一笔到期 = 审计时刻；拿不到证明、陈旧提示、失败、未完成、协调路径
  都按有活处理；
- 派发侧目录戳变化唤醒车道（外部写者/未登记放入）；本进程确认失败留下脏行时经脏行钩子唤醒车道；
- 派发延迟守护：车道空载退避中（等待被钉成 30 s），/ask 主路径一拍内派发（不经车道）；未登记放入与就地改写（确认失败）
  的请求仍在数秒内被派发。
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import request_ready_index, request_worker
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.recovery_pending_index import private_projection_connection
from agent_py_agent.agent.gateway_parts.request_ready_index import (
    pending_ready_change,
    reconcile_ready_slice,
)
from agent_py_agent.cli import gateway_loops
from agent_py_agent.cli.gateway_loop_backoff import IdleBackoff, LaneIdle


@pytest.fixture(autouse=True)
def _legacy_ready_index_mode():
    from agent_py_agent.agent.user_space import kept_files

    with kept_files.writable_process_scope(False):
        yield


def _paths(tmp_path):
    paths = gateway_paths_from_root((tmp_path / "gateway").resolve())
    request_worker.ensure_gateway_folders(paths)
    return paths


def _payload(name, *, due=0.0, **extra):
    return {"id": name, "kind": "ask", "status": "pending", "user_id": name,
            "created_at": 1.0, "not_before_at": due, **extra}


def _write(path, payload):
    path.write_text(json.dumps(payload), encoding="utf-8")


def _settled(inbox, **kwargs):
    seen = []
    remaining = reconcile_ready_slice(inbox, on_settled=seen.append, **kwargs)
    return remaining, seen


def _set_audit(paths, next_at):
    db = sqlite3.connect(paths.inbox.parent.parent / "request-ready.sqlite3")
    try:
        db.execute("UPDATE audit SET next_at=? WHERE id=1", (next_at,))
        db.commit()
    finally:
        db.close()


def test_reconcile_reports_settled_only_with_a_domain_proof(tmp_path):
    paths = _paths(tmp_path)
    remaining, seen = _settled(paths.inbox)
    assert remaining is True and not seen, "发现页还没确认 EOF：有活"
    remaining, seen = _settled(paths.inbox)
    assert remaining is False and len(seen) == 1, "空目录、发现到尾、无脏行：慢路径到尾即证明"
    assert time.time() < seen[0] <= time.time() + 31, "到期取下一次审计时刻"
    remaining, again = _settled(paths.inbox)
    assert remaining is False and again == seen, "快路径同样给出证明"
    _write(paths.inbox / "legacy.json", _payload("legacy"))
    remaining, seen = _settled(paths.inbox)
    assert not seen, "本片发现并发布了未登记的放入：有活"
    assert _settled(paths.inbox)[1], "下一片快路径无事"
    assert not _settled(paths.inbox, stale_names=("legacy.json",))[1], "陈旧提示：有活"
    with pytest.raises(RuntimeError):
        with pending_ready_change(paths.inbox / "torn.json", _payload("torn")):
            _write(paths.inbox / "torn.json", _payload("torn"))
            raise RuntimeError("crash between write and confirm")
    assert not _settled(paths.inbox)[1], "脏行（写前登记未确认）：有活"
    while reconcile_ready_slice(paths.inbox):
        pass
    _set_audit(paths, time.time() - 1)
    remaining, seen = _settled(paths.inbox)
    assert not seen and remaining is True, "审计到期且有审计页：有活"


@pytest.mark.parametrize("visible_sweep", [False, True], ids=["sweep-uncommitted", "audit-uncommitted"])
def test_ready_index_schema_not_visible_until_first_writer_commits(tmp_path, visible_sweep):
    paths = _paths(tmp_path)
    db_path = paths.root / "request-ready.sqlite3"
    _write(paths.inbox / "legacy.json", _payload("legacy"))
    with private_projection_connection(db_path) as writer:
        if visible_sweep:
            writer.execute("CREATE TABLE sweep(id INTEGER PRIMARY KEY, stamp TEXT, cookie TEXT, complete INTEGER)")
            writer.commit()
        writer.execute("BEGIN IMMEDIATE")
        request_ready_index._initialize(writer)
        assert db_path.is_file()
        assert writer.execute("PRAGMA user_version").fetchone() == (3,)
        with private_projection_connection(db_path, read_only=True) as reader:
            assert reader.execute("PRAGMA user_version").fetchone() == (0,)
            tables = reader.execute("SELECT name FROM sqlite_schema WHERE name IN ('sweep','audit')").fetchall()
            assert tables == ([('sweep',)] if visible_sweep else [])
        assert _settled(paths.inbox, stale_names=("legacy.json",)) == (True, [])
        assert request_ready_index._peek_coalesced_ready_names(paths.inbox) == ("legacy.json",)

    dispatcher = _dispatcher(paths)
    for _ in range(5):
        if isinstance(dispatcher._ready_index_lane_step(()), LaneIdle):
            break
    else:
        pytest.fail("已提交的 schema 未能经原维护车道发现待派发请求并追平")
    with private_projection_connection(db_path, read_only=True) as reader:
        assert reader.execute("SELECT name, dirty FROM requests").fetchall() == [("legacy.json", 0)]
    assert not request_ready_index._peek_coalesced_ready_names(paths.inbox)


@pytest.mark.parametrize("table", ["sweep", "audit"])
def test_current_ready_schema_missing_table_is_a_real_failure(tmp_path, table):
    paths = _paths(tmp_path)
    db_path = paths.root / "request-ready.sqlite3"
    with private_projection_connection(db_path) as writer:
        request_ready_index._initialize(writer)
        writer.execute(f"DROP TABLE {table}")
    with pytest.raises(sqlite3.OperationalError, match=f"no such table: {table}"):
        _settled(paths.inbox)


def test_audit_due_on_an_empty_index_settles_with_the_next_audit(tmp_path):
    paths = _paths(tmp_path)
    while reconcile_ready_slice(paths.inbox):
        pass
    _set_audit(paths, time.time() - 1)
    remaining, seen = _settled(paths.inbox)
    assert remaining is False and seen and seen[0] >= time.time() + 29, "空表审计到尾：下一次审计 30 s 后"


def _dispatcher(paths):
    dispatcher = object.__new__(gateway_loops._RequestDispatcher)
    dispatcher.paths = paths
    dispatcher.context = SimpleNamespace()
    dispatcher._scan_gate = request_worker.GatewayInboxScanGate()
    dispatcher._commit_background_segment = lambda operation, watermark: operation()
    return dispatcher


def test_lane_step_idles_until_the_audit_and_never_on_work(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    dispatcher = _dispatcher(paths)
    while reconcile_ready_slice(paths.inbox):
        pass
    result = dispatcher._ready_index_lane_step(())
    assert isinstance(result, LaneIdle), "无脏、无到期：空载"
    assert 0.6 <= float(result) <= 0.8 and 0 < result.due_seconds <= 30.5, "到期不越过下一次审计"
    assert not isinstance(dispatcher._ready_index_lane_step(("x.json",)), LaneIdle), "陈旧提示：有活"
    monkeypatch.setattr(request_ready_index, "reconcile_ready_slice", lambda *_a, **_k: True)
    result = dispatcher._ready_index_lane_step(())
    assert not isinstance(result, LaneIdle) and result == gateway_loops.GATEWAY_REQUEST_POLL_INTERVAL_SECONDS

    def broken(*_args, **_kwargs):
        raise OSError("projection unavailable")

    monkeypatch.setattr(request_ready_index, "reconcile_ready_slice", broken)
    result = dispatcher._ready_index_lane_step(())
    assert not isinstance(result, LaneIdle) and result > 0, "失败不是空载"


def test_scan_gate_wakes_the_lane_only_on_directory_change(tmp_path):
    paths = _paths(tmp_path)
    gate = request_worker.GatewayInboxScanGate()
    calls = []
    gate.note_inbox_changed = lambda: calls.append(())
    gate.should_scan(paths.inbox)
    assert calls == [], "未交给后台车道维护时不唤醒"
    gate.ready_reconcile_in_background = True
    gate.should_scan(paths.inbox)
    assert calls == [()], "首个样本与空基线不同"
    gate.record_scan(paths.inbox, processed=0, deferred_present=False)
    gate.should_scan(paths.inbox)
    assert calls == [()], "目录未变：不唤醒"
    gate.mark_ready_index_changed()
    _write(paths.inbox / "new.json", _payload("new"))
    gate.should_scan(paths.inbox)
    assert calls == [(), ()], "目录有增删即唤醒，且不被同拍到达的发布通知吞掉"


class _Lane:
    """只跑就绪索引一条车道（真实步），空载等待钉成 30 s。"""

    def __init__(self, dispatcher):
        self.lanes = gateway_loops._DispatcherMaintenanceLanes(dispatcher)
        gate = dispatcher._scan_gate
        gate.note_ready_stale = self.lanes._note_ready_stale
        gate.note_inbox_changed = self.lanes._note_inbox_changed
        gate.ready_reconcile_in_background = True
        self.results = []
        self.results_changed = threading.Condition()

        def step():
            result = self.lanes._repair_ready_slice()
            with self.results_changed:
                self.results.append(result)
                self.results_changed.notify_all()
            return result

        self.worker = threading.Thread(target=self.lanes._run, args=(gateway_loops._READY_INDEX_SITE, step),
                                       daemon=True)

    def __enter__(self):
        self.worker.start()
        deadline = time.monotonic() + 10
        while not any(isinstance(result, LaneIdle) for result in self.results):
            assert time.monotonic() < deadline, "车道应进入空载退避"
            time.sleep(0.01)
        time.sleep(0.3)
        return self

    def __exit__(self, *_exc):
        self.lanes.stop(5)
        self.worker.join(5)
        assert not self.worker.is_alive()


def _dispatch_until_claimed(paths, gate, name, timeout=5.0):
    submitted = []
    started = time.monotonic()
    while time.monotonic() - started < timeout:
        request_worker.dispatch_pending_requests(
            paths, request_worker.AdmissionLimits(8, 32),
            lambda claim, _owner, _key: submitted.append(claim.request_id), scan_gate=gate,
        )
        if name in submitted:
            return time.monotonic() - started
        time.sleep(gateway_loops.GATEWAY_REQUEST_POLL_INTERVAL_SECONDS)
    return None


@pytest.fixture
def quiet(monkeypatch):
    monkeypatch.setattr(IdleBackoff, "next_wait", lambda self, idle: 30.0)
    monkeypatch.setattr(request_worker, "admission", request_worker.GatewayAdmission())


def test_unregistered_drop_is_dispatched_promptly_while_lane_is_backed_off(tmp_path, quiet):
    paths = _paths(tmp_path)
    dispatcher = _dispatcher(paths)
    gate = dispatcher._scan_gate
    with _Lane(dispatcher) as lane:
        assert _dispatch_until_claimed(paths, gate, "none", timeout=0.3) is None
        before = len(lane.results)
        _write(paths.inbox / "external.json", _payload("external"))
        elapsed = _dispatch_until_claimed(paths, gate, "external")
        assert elapsed is not None and elapsed < 3.0, "未登记的放入应经派发侧目录戳唤醒车道后数秒内派发"
        # 提交可先被派发读到，维护线程随后才登记此轮的结果。
        with lane.results_changed:
            assert lane.results_changed.wait_for(lambda: len(lane.results) > before, timeout=3.0)


def test_confirm_failure_in_place_rewrite_is_dispatched_promptly(tmp_path, quiet, monkeypatch):
    paths = _paths(tmp_path)
    path = paths.inbox / "deferred.json"
    later = time.time() + 600
    with pending_ready_change(path, _payload("deferred", due=later)):
        _write(path, _payload("deferred", due=later))
    dispatcher = _dispatcher(paths)
    gate = dispatcher._scan_gate
    with _Lane(dispatcher):
        assert _dispatch_until_claimed(paths, gate, "deferred", timeout=0.3) is None, "仍在退避期内"
        real_publish = request_ready_index._publish
        failures = []

        def publish_once_broken(*args, **kwargs):
            if not failures:
                failures.append(True)
                raise sqlite3.OperationalError("database is locked")
            return real_publish(*args, **kwargs)

        monkeypatch.setattr(request_ready_index, "_publish", publish_once_broken)
        stamp = paths.inbox.stat().st_mtime_ns
        with pending_ready_change(path, _payload("deferred", due=0.0)):
            _write(path, _payload("deferred", due=0.0))
        assert failures and paths.inbox.stat().st_mtime_ns == stamp, "就地改写：目录戳不变，只能靠脏行钩子"
        elapsed = _dispatch_until_claimed(paths, gate, "deferred")
        assert elapsed is not None and elapsed < 3.0, "确认失败的就地改写应经脏行钩子唤醒车道后数秒内派发"


def test_ask_path_request_is_dispatched_promptly_while_lane_is_backed_off(tmp_path, quiet):
    # /ask 主路径（规范原子写 → 登记 + 确认 → 发布通知）不经过就绪索引车道：去掉目录提示、车道钉在 30 s 退避里也在一拍内派发。
    paths = _paths(tmp_path)
    dispatcher = _dispatcher(paths)
    gate = dispatcher._scan_gate
    with _Lane(dispatcher) as lane:
        gate.note_inbox_changed = None
        assert _dispatch_until_claimed(paths, gate, "none", timeout=0.3) is None
        before = len(lane.results)
        write_json_file_atomic(paths.inbox / "asked.json", _payload("asked"))
        elapsed = _dispatch_until_claimed(paths, gate, "asked")
        assert elapsed is not None and elapsed < 1.0, "/ask 主路径不依赖就绪索引车道"
        assert len(lane.results) == before, "车道仍在退避中，没有被这次入队唤醒"


def test_directory_hint_wakes_only_a_backed_off_lane(tmp_path):
    lanes = gateway_loops._DispatcherMaintenanceLanes(SimpleNamespace(paths=None))
    lanes._note_inbox_changed()
    assert not lanes._ready_wake.is_set(), "平常节拍下不加步（负载下与原来一致）"
    lanes._ready_backed_off = True
    lanes._note_inbox_changed()
    assert lanes._ready_wake.is_set(), "空载退避中立即唤醒"


def test_lane_marks_backed_off_only_beyond_its_cadence(monkeypatch):
    lanes = gateway_loops._DispatcherMaintenanceLanes(SimpleNamespace(paths=None))
    observed = []
    feed = iter([LaneIdle(0.7, 30.0), LaneIdle(0.7, 30.0), 0.7, LaneIdle(0.7, 30.0)])

    class _Wake:
        def clear(self):
            pass

        def wait(self, _timeout):
            observed.append(lanes._ready_backed_off)
            return False

    lanes._ready_wake = _Wake()
    steps = []

    def step():
        steps.append(1)
        if len(steps) >= 4:
            lanes._stop.set()
        return next(feed)

    lanes._run(gateway_loops._READY_INDEX_SITE, step)
    assert observed == [False, True, False, False], "首个空载等待等于平常节拍；倍增后才算退避；有活立即清除"
    assert lanes._ready_backed_off is False


def test_lane_registers_and_unregisters_the_dirty_waker(tmp_path, quiet):
    paths = _paths(tmp_path)
    dispatcher = _dispatcher(paths)
    with _Lane(dispatcher):
        assert request_ready_index._DIRTY_WAKERS.get(str(paths.inbox))
    assert not request_ready_index._DIRTY_WAKERS.get(str(paths.inbox)), "车道退出后注销"


def test_deferred_move_indexing_wakes_the_lane(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    calls = []
    unregister = request_ready_index.register_ready_dirty_waker(paths.inbox, lambda: calls.append("wake"))
    try:
        source = paths.processing / "back.json"
        _write(source, _payload("back"))

        def unavailable(*_args, **_kwargs):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(request_ready_index, "pending_ready_change", unavailable)
        request_ready_index.move_pending_request(source, paths.inbox / "back.json")
        assert (paths.inbox / "back.json").is_file() and calls == ["wake"], "搬运照常，登记失败后唤醒车道补偿"
    finally:
        unregister()
    unregister()
