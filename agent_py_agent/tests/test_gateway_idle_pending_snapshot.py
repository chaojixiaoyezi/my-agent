"""限时维护的空页证据、超时退避与冷库头提示。"""
import json
import os
import sqlite3
import time
from contextlib import closing
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import recovery
from agent_py_agent.agent.gateway_parts import recovery_pending_index as pending
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.io import sqlite_probe
from agent_py_agent.agent.io.readonly_sqlite import readonly_sqlite_connection
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.cli.gateway_loop_backoff import IdleBackoff, LaneIdle


@pytest.fixture(autouse=True)
def _legacy_file_mode():
    with kept_files.writable_process_scope(False):
        yield


def _dispatcher(root):
    dispatcher = object.__new__(loops._RequestDispatcher)
    dispatcher.paths = gateway_paths_from_root(root)
    dispatcher.bootstrap_agent = SimpleNamespace(config=SimpleNamespace(retention_scan_slice_ms=5000))
    dispatcher._commit_background_segment = lambda operation, watermark: operation()
    dispatcher._terminal_projection_startup = False
    dispatcher._projection_backoff = loops.LoopErrorBackoff()
    dispatcher._reconcile_backoff = loops.LoopErrorBackoff()
    return dispatcher


@pytest.mark.parametrize("kind", ["receipt", "terminal"])
def test_settled_tick_is_one_snapshot_without_historical_probes(tmp_path, monkeypatch, kind):
    from agent_py_agent.agent.gateway_parts import inbox_fairness

    monkeypatch.setattr(inbox_fairness, "reconcile_gateway_inbox", lambda *a, **kw: None)
    dispatcher = _dispatcher(tmp_path)
    paths = dispatcher.paths
    directory = paths.terminal if kind == "terminal" else paths.root / "input_receipts"
    directory.mkdir(parents=True)
    index = pending.RecoveryPendingIndex(paths.root)
    path = directory / "history.json"
    path.write_text("{}")
    for _ in range(2):
        index.refresh(kind, directory)
    (key, version), = index.page(kind)
    assert index.acknowledge(kind, key, version, pending.projection_file_stamp(path))
    assert index.settled(kind, directory)
    monkeypatch.setattr(recovery, "_terminal_marker_audit_matches", lambda *a: True)
    step = dispatcher._projection_lane_step if kind == "terminal" else dispatcher._reconcile_lane_step
    step()
    # 首次投影会强制启动完整发现，最后一个非空目录页之后还需一次 EOF。
    if not index.caught_up(kind):
        step()
    assert index.settled(kind, directory)
    probes = []
    reads = []
    original_stamp, original_read = pending.projection_file_stamp, pending.readonly_sqlite_connection

    def stamp(leaf):
        probes.append(leaf)
        return original_stamp(leaf)

    def read(db, **options):
        if db == index.path:
            reads.append(db)
        return original_read(db, **options)

    monkeypatch.setattr(pending, "projection_file_stamp", stamp)
    monkeypatch.setattr(pending, "readonly_sqlite_connection", read)
    # 空载证明的库戳离开 2 秒粗粒度窗口时要再读一次库；这里按已离开窗口计，免得负载高时两拍之间跨过窗口。
    monkeypatch.setattr(pending, "cache_entry_trustworthy", lambda _ns: True)
    delay = step()
    # R5-D：已结论的一拍至多读一次快照（立起进程内空载证明），证明仍成立的下一拍不再开库，也不逐个探历史文件。
    assert len(reads) <= 1 and probes == []
    if kind == "receipt":
        assert isinstance(delay, LaneIdle)
    reads.clear()
    step()
    assert (len(reads), len(probes)) == (0, 0)
    with index.connect() as db:
        index._set(db, f"scan_after_{kind}", 0)
    step()
    assert path in probes, "到期须继续审计"
    pending.record_canonical_change(path)
    assert not index.settled(kind, directory)


@pytest.mark.parametrize("kind", ["receipt", "terminal"])
def test_deadline_only_yields_back_off_but_progress_resets(tmp_path, monkeypatch, kind):
    dispatcher = _dispatcher(tmp_path)
    dispatcher.paths.terminal.mkdir(parents=True)
    checked = 0

    def repair(*args, page_report, **kwargs):
        page_report.update(selected=checked, budget_exhausted=True, scan_pending=True)
        return 0, []

    monkeypatch.setattr(loops, "repair_gateway_terminal_projections", repair)
    dispatcher._reconcile_inputs_once = lambda **kwargs: dict(checked=checked, yielded=True, deadline_yield=True)
    idle = IdleBackoff()

    def tick():
        result = dispatcher._projection_lane_step() if kind == "terminal" else dispatcher._reconcile_lane_step()
        return idle.next_wait(result) if isinstance(result, LaneIdle) else float(result)

    assert max(tick() for _ in range(4)) > 0.75
    checked = 1
    assert tick() == 0.75


@pytest.mark.skipif(os.name == "nt", reason="POSIX 借读库头")
def test_cold_wal_unchanged_generation_survives_descriptor_churn(tmp_path, monkeypatch):
    db = tmp_path / "cold.db"
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE t(i)")
    calls = []
    original = sqlite_probe._opened_sqlite_header

    def header(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(sqlite_probe, "_opened_sqlite_header", header)

    def read():
        with readonly_sqlite_connection(db, blocking=False, stable_wal_snapshot=True) as conn:
            assert conn.execute("SELECT count(*) FROM t").fetchone() == (0,)

    read()
    with open(os.devnull, "rb"):
        read()
    assert len(calls) == 1
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA journal_mode=DELETE")
    read()
    assert len(calls) == 2


def test_input_writing_before_rename_cancels_idle_even_without_directory_change(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts import input_delivery_service as inputs

    paths = gateway_paths_from_root(tmp_path)
    directory = paths.root / "input_receipts"
    directory.mkdir()
    index = pending.RecoveryPendingIndex(paths.root)
    index.refresh("receipt", directory)
    index.refresh("receipt", directory)
    assert index.settled("receipt", directory)
    seen = []
    deadline = loops.time.monotonic() + 5
    summary = inputs.reconcile_gateway_input_receipts(paths, None, deadline=deadline)
    assert summary.get("receipt_domain_settled") is True
    version = index.begin("receipt", "writing")

    def settle(paths, agent, page, summary, *args, write_cursor=True, count_quarantined=True, every_pending=False):
        seen.extend(page)
        return summary

    monkeypatch.setattr(inputs, "_settle_receipt_page", settle)
    summary = inputs.reconcile_gateway_input_receipts(paths, None, deadline=deadline)
    assert not summary.get("receipt_domain_settled")
    assert seen == [directory / "writing.json"]
    assert index.page("receipt")[0][1] >= version


class _Clock:
    """真实时钟加模拟偏移：车道睡眠与模拟慢盘都只推进偏移。"""

    def __init__(self):
        self.offset = 0.0

    def __getattr__(self, name):
        return getattr(time, name)

    def monotonic(self):
        return time.monotonic() + self.offset

    def time(self):
        return time.time() + self.offset


def _confirmed_rows(dispatcher, kind, count):
    directory = dispatcher.paths.terminal if kind == "terminal" else dispatcher.paths.root / "input_receipts"
    directory.mkdir(parents=True)
    for number in range(count):
        (directory / f"r{number:05d}.json").write_text("{}")
    index = pending.RecoveryPendingIndex(dispatcher.paths.root)
    for _ in range(count):
        index.refresh(kind, directory)
        while page := index.page(kind):
            for key, version in page:
                assert index.acknowledge(kind, key, version, pending.projection_file_stamp(directory / f"{key}.json"))
        if index.settled(kind, directory):
            return index, directory
    raise AssertionError("历史行未能静置")


@pytest.mark.parametrize("kind", ["receipt", "terminal"])
def test_overrun_tick_that_advanced_discovery_keeps_pace(tmp_path, monkeypatch, kind):
    from agent_py_agent.agent.gateway_parts import inbox_fairness
    from agent_py_agent.agent.gateway_parts import input_delivery_service as inputs

    monkeypatch.setattr(inbox_fairness, "reconcile_gateway_inbox", lambda *a, **kw: None)
    monkeypatch.setattr(recovery, "_terminal_marker_audit_matches", lambda *a: True)
    dispatcher = _dispatcher(tmp_path)
    index, _directory = _confirmed_rows(dispatcher, kind, 400)
    with index.connect() as db:
        index._set(db, f"scan_after_{kind}", 0)
    clock = _Clock()
    monkeypatch.setattr(loops, "time", clock)
    monkeypatch.setattr(inputs, "time", clock)
    scanned = []
    original_page = pending.directory_page

    def directory_page(*args, **kwargs):
        names, cookie, complete = original_page(*args, **kwargs)
        scanned.append(len(names))
        return names, cookie, complete

    monkeypatch.setattr(pending, "directory_page", directory_page)
    owner, name = ((loops, "repair_gateway_terminal_projections") if kind == "terminal"
                   else (inputs, "_reconcile_receipt_paths"))
    original = getattr(owner, name)

    def overrun(*args, **kwargs):
        result = original(*args, **kwargs)
        clock.offset += 10  # 本片做完才越过时限，只模拟慢盘。
        return result

    monkeypatch.setattr(owner, name, overrun)
    step = dispatcher._projection_lane_step if kind == "terminal" else dispatcher._reconcile_lane_step
    idle = IdleBackoff()
    waits = []
    for _ in range(6):
        result = step()
        waits.append(idle.next_wait(result) if isinstance(result, LaneIdle) else float(result))
    # 每拍都推进了发现游标、整轮尚未走完：这是真进展，须保持 0.75 秒节拍。
    assert len(scanned) >= 6 and min(scanned) > 0 and not index.caught_up(kind), scanned
    assert waits == [0.75] * 6, waits


def test_parked_closeout_is_rechecked_at_expiry_not_after_rotation(tmp_path, monkeypatch):
    dispatcher = _dispatcher(tmp_path)
    paths = dispatcher.paths
    index, directory = _confirmed_rows(dispatcher, "terminal", 160)
    clock = _Clock()
    for module in (loops, recovery, pending):
        monkeypatch.setattr(module, "time", clock)
    parked = set()
    monkeypatch.setattr(recovery, "_terminal_marker_audit_stamps", lambda *a: None)
    monkeypatch.setattr(recovery, "_terminal_projection_marker_matches",
                        lambda paths, canonical, **kw: canonical.stem not in parked)
    monkeypatch.setattr(recovery, "_terminal_projection_current_marker", lambda *a, **kw: {})
    woken = []
    original_wake = pending.RecoveryPendingIndex.wake

    def wake(self, kind, request_id, version):
        woken.append((request_id, clock.time()))
        return original_wake(self, kind, request_id, version)

    monkeypatch.setattr(pending.RecoveryPendingIndex, "wake", wake)
    step = dispatcher._projection_lane_step
    for _ in range(40):
        clock.offset += float(step())
        if index.caught_up("terminal"):
            break
    assert index.caught_up("terminal") and not woken
    # 选刚审计过的行：按页轮转要整整一圈（10 页）后才会再看到它。
    key = pending._get_inproc_audit_cursor(index.path, pending._regular_identity(index.path), "terminal", "")
    key = key or "r00159"
    marker = recovery._terminal_projection_marker_path(paths, key)
    marker.parent.mkdir(parents=True, exist_ok=True)
    expires = clock.time() + 60
    marker.write_text(json.dumps({"capability_closeout_pending": True, "capability_closeout_retry_at": expires}))
    parked.add(key)
    # 投影车道确认停放行时经同一入口读到停放期。
    assert recovery._terminal_projection_parked_until(paths, directory / f"{key}.json") == expires
    while clock.time() < expires + 900 and key not in {name for name, _moment in woken}:
        clock.offset += float(step())
    late = [moment - expires for name, moment in woken if name == key]
    assert late and late[0] <= 60, (late, len(woken))
