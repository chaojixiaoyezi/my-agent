"""R4-F02 原扫描、SQLite 批次和同代输入回执的让片与最终一致性。"""
import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event
from types import SimpleNamespace

from agent_py_agent.agent.common.json_io import locked_json_path, write_json_file_atomic_unlocked
from agent_py_agent.agent.gateway_parts import input_delivery_service as inputs
from agent_py_agent.agent.gateway_parts import io
from agent_py_agent.agent.gateway_parts import request_ready_index as ready
from agent_py_agent.agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.tests.test_pp1118_w2_receipt_diagnostics import _valid_receipt_dict
from agent_py_agent.tests.test_takeover_l03_request_ready_index import _paths, _payload, _write


def test_ready_reconcile_batches_one_owner_and_checks_source_outside_writer(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    while ready.reconcile_ready_slice(paths.inbox):
        pass
    names = [f"batch-{i:02d}" for i in range(16)]
    for number, name in enumerate(names):
        _write(paths.inbox / (name + ".json"), _payload(name, user_id="one", created_at=number+1))
    real = ready.private_projection_connection
    counts = Counter()
    writing = False

    @contextmanager
    def observe(*args, **kwargs):
        nonlocal writing
        with real(*args, **kwargs) as connection:
            writing = not kwargs.get("read_only")
            def trace(statement):
                if "SELECT name, due, queued FROM requests WHERE dirty=0 AND owner=" in statement:
                    counts["head"] += 1
            connection.set_trace_callback(trace)
            try:
                yield connection
            finally:
                connection.set_trace_callback(None)
                writing = False

    def check_stat(operation):
        def measure(path):
            assert not writing, f"请求原件或队列目录在 SQLite 写锁内取戳: {path.name}"
            return operation(path)
        return measure

    monkeypatch.setattr(ready, "private_projection_connection", observe)
    monkeypatch.setattr(ready, "projection_file_stamp", check_stat(ready.projection_file_stamp))
    monkeypatch.setattr(ready, "_inbox_stamp", check_stat(ready._inbox_stamp))
    while ready.reconcile_ready_slice(paths.inbox):
        pass
    assert counts["head"] == 1
    assert [path.stem for path, _ in ready.select_ready_requests(paths.inbox).candidates] == names
    with real(ready._database(paths.inbox), read_only=True) as db:
        assert db.execute("SELECT COUNT(*) FROM active_members").fetchone() == (len(names),)


def test_external_replace_after_observation_suppresses_old_callback_and_reconciles(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    while ready.reconcile_ready_slice(paths.inbox):
        pass
    held = paths.inbox / "external.json"
    _write(held, _payload(held.stem, due=1e14))
    pending = tmp_path / "arrival"
    _write(pending, _payload(held.stem, user_id="fresh"))
    real = ready.private_projection_connection
    observed = ready._observe
    seen = Event()

    def read(*args):
        result = observed(*args)
        if args[1] == held:
            seen.set()
        return result

    @contextmanager
    def interleave(*args, **kwargs):
        if seen.is_set() and pending.exists() and not kwargs.get("read_only"):
            pending.replace(held)
        with real(*args, **kwargs) as db:
            yield db

    monkeypatch.setattr(ready, "_observe", read)
    monkeypatch.setattr(ready, "private_projection_connection", interleave)
    callbacks = []
    for _ in range(10):
        if not ready.reconcile_ready_slice(paths.inbox, discovered_future=lambda path, row: callbacks.append(row)):
            break
    candidates = ready.select_ready_requests(paths.inbox).candidates
    assert seen.is_set() and not callbacks
    assert [(path, payload["user_id"]) for path, payload in candidates] == [(held, "fresh")]


def test_input_writer_busy_and_expired_budget_keep_receipts_for_next_slice(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    names = [f"gwreq-budget-{i}" for i in range(5)]
    for name in names:
        io.write_json_file_atomic(inputs.gateway_input_receipt_path(paths, name), _valid_receipt_dict(name))
    index = RecoveryPendingIndex(paths.root)
    with ThreadPoolExecutor(1) as readers, locked_json_path(index.path):
        result = readers.submit(inputs.reconcile_gateway_input_receipts, paths, object()).result(timeout=5)
    assert result["checked"] == 0 and result["deferred_busy"] == 1
    dispatcher = object.__new__(loops._RequestDispatcher)
    dispatcher.paths = paths
    dispatcher.bootstrap_agent = SimpleNamespace(config=SimpleNamespace(retention_scan_slice_ms=25,
                                                                       retention_scan_slice_entries=3))
    clock = [1.0]
    original = inputs._reconcile_receipt_path
    def visit(*args, **kwargs):
        clock[0] += 0.031
        return original(*args, **kwargs)
    monkeypatch.setattr(loops, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(inputs, "_reconcile_receipt_path", visit)
    for name in names:
        summary = dispatcher._reconcile_inputs_once(yield_to_dispatch=False)
        assert summary["yielded"] and summary["checked"] == summary["consumed"] == 1
        cursor = json.loads((paths.root / "input_receipts/state/reconcile_cursor.json").read_bytes())
        assert cursor["last_name"] == name + ".json"
    assert not index.page("receipt") and index.caught_up("receipt")


def test_changed_receipt_during_external_proof_keeps_original_obligation(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    name = "gwreq-proof-change"
    path = inputs.gateway_input_receipt_path(paths, name)
    io.write_json_file_atomic(path, _valid_receipt_dict(name, state="terminal_unknown"))
    index = RecoveryPendingIndex(paths.root)
    index.refresh("receipt", path.parent)
    page = index.page("receipt")
    entered, release = Event(), Event()

    def proof(*args):
        entered.set()
        assert release.wait(5)
        return True

    def acknowledge():
        token = inputs._receipt_page_versions.set((str(paths.root), page))
        try:
            inputs._ack_reconciled_receipt(paths, object(), path, blocking=False)
        finally:
            inputs._receipt_page_versions.reset(token)

    monkeypatch.setattr(inputs, "_is_settled_terminal_unknown", proof)
    with ThreadPoolExecutor(1) as readers:
        result = readers.submit(acknowledge)
        try:
            assert entered.wait(5)
            with locked_json_path(path, blocking=False):
                write_json_file_atomic_unlocked(path, _valid_receipt_dict(name, state="queued"))
        finally:
            release.set()
        result.result(5)
    assert index.page("receipt") == page
    io.write_json_file_atomic(path, _valid_receipt_dict(name, state="consumed"))
    inputs.reconcile_gateway_input_receipts(paths, object())
    assert not index.page("receipt")


def test_direct_publication_allows_other_request_while_checking_terminal(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    first, second = (paths.inbox / (name + ".json") for name in ("direct", "other"))
    observed = paths.inbox.parent / "terminal" / first.name
    check = ready.projection_file_stamp
    reading, release = Event(), Event()

    def wait_for_other(path):
        if path == observed and not release.is_set():
            reading.set()
            assert release.wait(5)
        return check(path)

    monkeypatch.setattr(ready, "projection_file_stamp", wait_for_other)
    with ThreadPoolExecutor(1) as executor:
        writer = executor.submit(io.write_json_file_atomic, first, _payload(first.stem))
        try:
            assert reading.wait(5)
            io.write_json_file_atomic(second, _payload(second.stem), blocking=False)
            assert second.is_file()
        finally:
            release.set()
        writer.result(5)
    assert {p for p, _ in ready.select_ready_requests(paths.inbox).candidates} == {first, second}
