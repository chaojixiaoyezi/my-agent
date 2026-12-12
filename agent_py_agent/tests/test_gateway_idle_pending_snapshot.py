"""限时维护的空页证据、超时退避与冷库头提示。"""
import os
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import recovery
from agent_py_agent.agent.gateway_parts import recovery_pending_index as pending
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.io import sqlite_probe
from agent_py_agent.agent.io.readonly_sqlite import readonly_sqlite_connection
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.cli.gateway_loop_backoff import IdleBackoff, LaneIdle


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
    delay = step()
    assert (len(reads), len(probes)) == (1, 0)
    if kind == "receipt":
        assert isinstance(delay, LaneIdle)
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

    def settle(paths, agent, page, summary, *args):
        seen.extend(page)
        return summary

    monkeypatch.setattr(inputs, "_settle_receipt_page", settle)
    summary = inputs.reconcile_gateway_input_receipts(paths, None, deadline=deadline)
    assert not summary.get("receipt_domain_settled")
    assert seen == [directory / "writing.json"]
    assert index.page("receipt")[0][1] >= version
