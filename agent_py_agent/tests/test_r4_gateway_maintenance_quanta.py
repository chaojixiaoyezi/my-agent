"""R4-F02 原扫描、SQLite 批次和同代输入回执的让片与最终一致性。"""
import json
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.json_io import (
    check_io_deadline,
    locked_json_path,
    write_json_file_atomic_unlocked,
)
from agent_py_agent.agent.gateway_parts import input_delivery_service as inputs
from agent_py_agent.agent.gateway_parts import io, recovery
from agent_py_agent.agent.gateway_parts import request_ready_index as ready
from agent_py_agent.agent.gateway_parts.queue_service import claim_request
from agent_py_agent.agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex
from agent_py_agent.agent.gateway_parts.request_client import GatewayAskParams, submit_gateway_ask
from agent_py_agent.agent.gateway_parts.request_continuation import _record_model_wait
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.tests.test_pp1118_w2_receipt_diagnostics import _valid_receipt_dict
from agent_py_agent.tests.test_sqlite_scope_checkpoint_reset import (
    isolated_sqlite_cache as isolated_sqlite_cache,
)
from agent_py_agent.tests.test_takeover_l03_request_ready_index import _paths, _payload, _write
from agent_py_agent.tests.test_takeover_p1_sidecar_lifecycle import _old_birth


@pytest.fixture(autouse=True)
def _legacy_loose_gateway_scope():
    with kept_files.writable_process_scope(False):
        yield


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
    index.refresh("receipt", inputs.gateway_input_receipt_path(paths, names[0]).parent)
    before = dict(index.page("receipt"))
    dispatcher = object.__new__(loops._RequestDispatcher)
    dispatcher.paths = paths
    dispatcher.bootstrap_agent = SimpleNamespace(config=SimpleNamespace(retention_scan_slice_ms=25,
                                                                       retention_scan_slice_entries=3))
    clock = [time.monotonic()]
    original = inputs._reconcile_receipt_path
    visits = []

    def visit(*args, **kwargs):
        result = original(*args, **kwargs)
        visits.append(args[2])
        if len(visits) == 1:
            clock[0] += 0.031
        return result

    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(inputs, "_reconcile_receipt_path", visit)
    summary = dispatcher._reconcile_inputs_once(yield_to_dispatch=False)
    # 一片的第一条用自己的时间办完并确认；到点只是不再开始后面的。
    assert summary["yielded"] and summary["checked"] == summary["consumed"] == 1 and summary["pending_ack"] == 0
    cursor_path = paths.root / "input_receipts/state/reconcile_cursor.json"
    assert json.loads(cursor_path.read_bytes())["last_name"] == visits[0].name
    assert dict(index.page("receipt")) == {name: version for name, version in before.items() if name != visits[0].stem}
    for _ in range(len(names) * 2):
        dispatcher._reconcile_inputs_once(yield_to_dispatch=False)
        if not index.page("receipt") and index.caught_up("receipt"):
            break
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


@pytest.mark.parametrize("busy", ["turn", "processing_record"])
def test_dead_model_wait_finishes_after_scan_budget_and_skips_busy_original(tmp_path, monkeypatch, busy):
    paths = _paths(tmp_path)
    _, dead = _old_birth(True)
    original_attempts = {}
    for prompt in ("original one", "original two"):
        _, request, _ = submit_gateway_ask(paths, params=GatewayAskParams(prompt=prompt))
        claim = claim_request(paths, request)
        assert claim is not None and _record_model_wait(claim, prompt, "prepared") == "recorded"
        payload = io.read_json_snapshot(claim.path).payload
        payload.update(lease_process_identity=dead, lease_heartbeat_at=1)
        io.write_json_file_atomic(claim.path, payload)
        original_attempts[claim.path] = payload["execution_attempt_id"], payload["lease_epoch"]
    blocked, ready_path = (path for path in paths.processing.iterdir() if path.suffix == ".json")
    before = blocked.read_bytes()
    checked, locked = Event(), Event()

    commit = recovery._commit_stale_processing_failure

    def expire_scan(*args, **kwargs):
        deadline = io._gateway_request_deadline()
        assert deadline is not None
        deadline.deadline = time.monotonic() - 1
        return commit(*args, **kwargs)

    terminalize = recovery.terminalize_gateway_request_file

    def hold_after_discovery(paths, path, *args, **kwargs):
        if busy == "processing_record" and path == blocked and not locked.is_set():
            checked.set()
            assert locked.wait(5)
        return terminalize(paths, path, *args, **kwargs)

    monkeypatch.setattr(recovery, "_commit_stale_processing_failure", expire_scan)
    monkeypatch.setattr(recovery, "terminalize_gateway_request_file", hold_after_discovery)
    scan = recovery.ProcessingRecoveryScan()
    context = recovery._RecoveryContext(time.time(), 1, 5, False, None, None)

    def run_slice():
        return recovery.recover_gateway_processing_slice(paths, scan, context, limit=16, slice_ms=500)

    def first_slice(result):
        assert result.summary["checked"] == 2 and result.summary["failed"] == 1
        assert not result.load_errors and blocked.read_bytes() == before
        assert not (paths.terminal / blocked.name).exists() and not ready_path.exists()

    try:
        with ThreadPoolExecutor(1) as pool:
            if busy == "turn":
                with io.gateway_turn_transition(paths, blocked.stem):
                    first_slice(pool.submit(run_slice).result(timeout=5))
            else:
                result = pool.submit(run_slice)
                assert checked.wait(5)
                with locked_json_path(blocked):
                    locked.set()
                    first_slice(result.result(timeout=5))
        recovered = run_slice()
        if recovered.summary["checked"] == 0:
            # 目录迭代器可能在上拍保留了 EOF，原车道下一片会重新打开目录。
            assert not scan.more and not recovered.load_errors
            recovered = run_slice()
        assert recovered.summary["failed"] == 1 and not recovered.load_errors
        assert not blocked.exists() and not list(paths.inbox.glob("*.json"))
        for path in (blocked, ready_path):
            terminal = io.read_json_snapshot(paths.terminal / path.name).payload
            response = io.read_json_snapshot(io.gateway_response_path(paths, path.stem)).payload
            assert terminal["turn_phase"] == "closed" and response == terminal["terminal_response"]
            assert (terminal["execution_attempt_id"], terminal["lease_epoch"]) == original_attempts[path]
            assert response["error_code"] == "ACTIVE_TURN_OUTCOME_UNCERTAIN"
            assert response["side_effect_state"] == "unknown"
    finally:
        scan.close()


def test_projection_deadline_rolls_back_interrupted_write_and_commits_completed_write(
    tmp_path, monkeypatch, isolated_sqlite_cache,
):
    from agent_py_agent.agent.gateway_parts import recovery_pending_index as projection

    paths = _paths(tmp_path)
    index = RecoveryPendingIndex(paths.root)
    with index.connect() as db:
        db.execute("INSERT INTO meta VALUES ('before', 'retained')")

    clock = [time.monotonic()]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    timed = RecoveryPendingIndex(paths.root, blocking=False, deadline=clock[0] + 0.075)
    with pytest.raises(BlockingIOError, match="IO resource budget expired"), timed.connect() as overdue:
        assert overdue._projection_checkpoint_disabled
        overdue.execute("INSERT INTO meta VALUES ('overdue', 'must rollback')")
        clock[0] += 1
        check_io_deadline(timed.deadline)
    with index.connect() as resumed:
        assert resumed is overdue
        assert resumed.execute("SELECT value FROM meta WHERE key='overdue'").fetchone() is None
        assert resumed.execute("SELECT value FROM meta WHERE key='before'").fetchone() == ("retained",)
    timed = RecoveryPendingIndex(paths.root, blocking=False, deadline=clock[0] + 0.075)
    with timed.connect() as completed:
        assert completed is overdue
        completed.execute("INSERT INTO meta VALUES ('completed', 'retained')")
        clock[0] += 1
    with index.connect() as resumed:
        assert resumed.execute("SELECT value FROM meta WHERE key='completed'").fetchone() == ("retained",)
    projection.discard_budgeted_writer(index.path)


def test_ready_scan_defers_expired_source_read_and_revisits_original(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    while ready.reconcile_ready_slice(paths.inbox):
        pass
    original = paths.inbox / "timed-interleave.json"
    _write(original, _payload(original.stem))
    clock = [time.monotonic()]
    deadline = clock[0] + 0.075
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    read = io.read_json_snapshot
    read_deadlines = []

    def expire_snapshot(path, **kwargs):
        if path == original:
            read_deadlines.append(kwargs["deadline"])
            clock[0] += 0.080
        return read(path, **kwargs)

    deferred = []
    with monkeypatch.context() as patch:
        patch.setattr(io, "read_json_snapshot", expire_snapshot)
        assert ready.reconcile_ready_slice(paths.inbox, deadline=deadline, on_deferred=deferred.append)
    assert read_deadlines == [deadline]
    assert [(item.phase, item.reason) for item in deferred] == [("observe", "deadline")]
    for _ in range(10):
        if not ready.reconcile_ready_slice(paths.inbox, deadline=clock[0] + 0.075):
            break
    assert [path for path, _ in ready.select_ready_requests(paths.inbox).candidates] == [original]
