"""验证输入回执的有限对账、错误分流和热区快速路径。"""
import errno
import os
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.json_io import shared_json_file_lock
from agent_py_agent.agent.gateway_parts import input_delivery_service as inputs
from agent_py_agent.agent.gateway_parts import io
from agent_py_agent.agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.cli.gateway_loops import _RequestDispatcher
from agent_py_agent.tests.test_pp1118_w2_receipt_diagnostics import _valid_receipt_dict
from agent_py_agent.tests.test_takeover_l03_request_ready_index import _paths


@pytest.fixture(autouse=True)
def _legacy_file_mode():
    with kept_files.writable_process_scope(False):
        yield


def _write_receipts(paths, states):
    for state, name in states:
        io.write_json_file_atomic(inputs.gateway_input_receipt_path(paths, name), _valid_receipt_dict(name, state=state))


def _cursor(paths):
    return paths.root / "input_receipts" / "state" / "reconcile_cursor.json"


def test_http_input_commit_finishes_after_inbox_publication_crosses_deadline(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _write_receipts(paths, [("pending", "a")])
    receipt = inputs.read_gateway_input_receipt(paths, "a")
    inbox_path = paths.inbox / "a.json"
    now = time.monotonic()
    publish = inputs.write_json_file_atomic
    inbox_writes = []

    def publish_across_deadline(path, payload, **kwargs):
        nonlocal now
        publish(path, payload, **kwargs)
        if path == inbox_path:
            inbox_writes.append(path)
            now += 10.001

    monkeypatch.setattr(time, "monotonic", lambda: now)
    monkeypatch.setattr(inputs, "write_json_file_atomic", publish_across_deadline)
    with io.gateway_request_deadline_scope(10, http=True):
        with inputs.gateway_input_transition(paths, "a"):
            queued, created = inputs.queue_gateway_input_locked(paths, receipt)
        assert created and queued.state == "queued"
        assert io.gateway_request_remaining_seconds() > 0
    assert inputs.read_gateway_input_receipt(paths, "a", snapshot_only=True) == queued

    with io.gateway_request_deadline_scope(10, http=True):
        with inputs.gateway_input_transition(paths, "a"):
            _, created = inputs.queue_gateway_input_locked(paths, queued)
    assert not created
    assert inbox_writes == [inbox_path]


def test_post_action_commit_without_confirmed_effect_still_rejects_expired_request():
    with io.gateway_request_deadline_scope(0, http=True):
        with pytest.raises(io.GatewayLockDeadlineExpired) as caught, io.gateway_post_action_commit_scope():
            pytest.fail("未确认主操作时不得延长已过期请求")
    assert caught.value.effect_outcome == "not_started"


@pytest.mark.parametrize("candidate_seconds", [0.074, 0.076])
def test_reconcile_settles_acquired_page_after_candidates_exhaust_budget(tmp_path, monkeypatch, candidate_seconds):
    paths = _paths(tmp_path)
    _write_receipts(paths, [("queued", "a"), ("queued", "b")])
    now = time.monotonic()
    collect = inputs._reconcile_receipt_paths
    hot_area_stamp = inputs._hot_area_stamp

    def collect_across_deadline(*args, **kwargs):
        nonlocal now
        page = collect(*args, **kwargs)
        now += candidate_seconds
        return page

    def delayed_hot_area_stamp(*args, **kwargs):
        nonlocal now
        now += 0.002
        return hot_area_stamp(*args, **kwargs)

    monkeypatch.setattr(time, "monotonic", lambda: now)
    monkeypatch.setattr(inputs, "_reconcile_receipt_paths", collect_across_deadline)
    monkeypatch.setattr(inputs, "_hot_area_stamp", delayed_hot_area_stamp)
    summary = inputs.reconcile_gateway_input_receipts(paths, object(), limit=1, deadline=now + 0.075)
    assert summary["checked"] == summary["queued"] == 1
    assert summary["errors"] == 0
    first = io.read_json_snapshot(_cursor(paths)).payload["last_name"]
    assert first == "a.json" and (paths.inbox / first).is_file()
    assert not (paths.inbox / "b.json").exists()


@pytest.mark.parametrize("limit", [1, 3])
def test_busy_ack_retains_original_pending_version_and_allows_later_delivery(tmp_path, monkeypatch, limit):
    paths = _paths(tmp_path)
    _write_receipts(paths, [("consumed", "a"), ("consumed", "b"), ("queued", "c")])
    index = RecoveryPendingIndex(paths.root)
    first = inputs.gateway_input_receipt_path(paths, "a")
    queued = paths.inbox / "c.json"
    # 已有消费回执在持锁期间可沿可信版本缓存继续走到确认阶段。
    old = time.time() - 10
    os.utime(first, (old, old))
    index.refresh("receipt", first.parent)
    original_version = dict(index.page("receipt"))["a"]
    original_receipt = first.read_bytes()
    # 线程实际持锁，源预算冻结以隔离宿主调度抖动。
    monotonic = time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: monotonic)
    settled, held, release = Event(), Event(), Event()
    publications = []
    reconcile = inputs._reconcile_receipt_path
    write = inputs.write_json_file_atomic

    def hold_first_ack_lock():
        assert settled.wait(5)
        # 确认须取得同一文件锁的排他权。这里独立持有 OS 锁，未占进程内路径锁。
        with shared_json_file_lock(first):
            held.set()
            assert release.wait(5)

    def reconcile_then_lock(paths, agent, path, summary, **kwargs):
        result = reconcile(paths, agent, path, summary, **kwargs)
        if path == first and not settled.is_set():
            settled.set()
            assert held.wait(5)
        return result

    def observe_write(path, payload, **kwargs):
        write(path, payload, **kwargs)
        if path == queued:
            publications.append(path)

    def tick():
        return inputs.reconcile_gateway_input_receipts(paths, object(), limit=limit, deadline=time.monotonic() + 1)

    monkeypatch.setattr(inputs, "_reconcile_receipt_path", reconcile_then_lock)
    monkeypatch.setattr(inputs, "write_json_file_atomic", observe_write)
    with ThreadPoolExecutor(1) as locker:
        worker = locker.submit(hold_first_ack_lock)
        try:
            summary = tick()
            assert summary["pending_ack"] == summary["deferred_busy"] == 1
            assert summary["checked"] == limit and summary["errors"] == 0
            assert io.read_json_snapshot(_cursor(paths)).payload["last_name"] == ("a.json" if limit == 1 else "c.json")
            for _ in range(5):
                summary = tick()
                assert summary["errors"] == 0, summary
            assert not worker.done() and queued.is_file() and publications == [queued]
            assert io.read_json_snapshot(queued).payload == _valid_receipt_dict("c", state="queued")["prepared_request"]
            assert dict(index.page("receipt"))["a"] == original_version
            assert first.read_bytes() == original_receipt
        finally:
            release.set()
        worker.result(timeout=5)

    for _ in range(2):
        assert tick()["errors"] == 0
    assert [key for key, _ in index.page("receipt")] == ["c"]
    assert publications == [queued]


@pytest.mark.parametrize(("limit", "source_seconds", "pages"), [
    (1, 0.027, (("a",), ("b",), ("c",))),
    (3, 0.014, (("a", "b"), ("c", "a"))),
])
def test_expired_25ms_input_prefix_is_saved_before_next_owner_local_slice(tmp_path, monkeypatch, limit, source_seconds, pages):
    paths = _paths(tmp_path / "first")
    other = _paths(tmp_path / "other")
    states = [("consumed" if limit == 1 and name == "a" else "queued", name) for name in ("a", "b", "c")]
    _write_receipts(paths, states)
    _write_receipts(other, states)
    index = RecoveryPendingIndex(paths.root)
    index.refresh("receipt", paths.root / "input_receipts")
    before = index.page("receipt")
    dispatcher = object.__new__(_RequestDispatcher)
    dispatcher.paths = paths
    dispatcher.bootstrap_agent = SimpleNamespace(config=SimpleNamespace(retention_scan_slice_ms=25, retention_scan_slice_entries=limit))
    monotonic = time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: monotonic)
    visits, cursor_budgets = [], []
    reconcile = inputs._reconcile_receipt_path
    write = inputs.write_json_file_atomic

    def charge_source_io(paths, agent, path, summary, **kwargs):
        nonlocal monotonic
        result = reconcile(paths, agent, path, summary, **kwargs)
        visits.append(path)
        monotonic += source_seconds
        return result

    def record_cursor_budget(path, payload, **kwargs):
        if path == _cursor(paths):
            cursor_budgets.append((kwargs["blocking"], io.gateway_request_remaining_seconds()))
        write(path, payload, **kwargs)

    monkeypatch.setattr(inputs, "_reconcile_receipt_path", charge_source_io)
    monkeypatch.setattr(inputs, "write_json_file_atomic", record_cursor_budget)
    for page_number, names in enumerate(pages):
        visit_start = len(visits)
        summary = dispatcher._reconcile_inputs_once(yield_to_dispatch=False)
        assert summary["yielded"] and summary["errors"] == 0
        assert summary["checked"] == len(names) == summary["queued"] + summary["consumed"]
        assert tuple(path.stem for path in visits[visit_start:]) == names
        assert io.read_json_snapshot(_cursor(paths)).payload.get("last_name") == f"{names[-1]}.json"
        # 每片的第一条用自己的时间办完并确认；只有后面开始的那条会因为这一片到点而留着没确认。
        assert index.page("receipt") == (before[1:] if limit == 1 else before)
        if page_number == 0:
            assert summary["pending_ack"] == (0 if limit == 1 else 1) and not (paths.inbox / "c.json").exists()

    assert all(path.parent == paths.root / "input_receipts" for path in visits)
    assert (paths.inbox / "c.json").is_file()
    assert not list(other.inbox.glob("*.json")) and not _cursor(other).exists()
    assert len(cursor_budgets) == len(pages)
    for blocking, remaining in cursor_budgets:
        assert blocking is False and remaining == pytest.approx(0.075)


def test_first_receipt_slower_than_the_slice_is_settled_in_the_same_slice(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _write_receipts(paths, [("queued", "a"), ("queued", "b")])
    monotonic = time.monotonic()
    deadline = monotonic + 0.025
    read = inputs.read_gateway_input_receipt

    def expire_before_read(*args, **kwargs):
        nonlocal monotonic
        monotonic += 0.027
        return read(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(time, "monotonic", lambda: monotonic)
        patch.setattr(inputs, "read_gateway_input_receipt", expire_before_read)
        summary = inputs.reconcile_gateway_input_receipts(paths, object(), limit=2, deadline=deadline)
    # 一条要的时间比一片还长：照样办完它，这一片到此为止，下一片从后面那条接着办。
    assert summary["yielded"] and summary["checked"] == summary["queued"] == 1 and summary["errors"] == 0
    assert [path.name for path in paths.inbox.glob("*.json")] == ["a.json"]
    assert io.read_json_snapshot(_cursor(paths)).payload["last_name"] == "a.json"

    summary = inputs.reconcile_gateway_input_receipts(paths, object(), limit=1)
    assert summary["queued"] == 1 and (paths.inbox / "b.json").is_file()


@pytest.mark.parametrize("folder", ["inbox", "processing"])
def test_hot_input_never_opens_the_terminal_locator(tmp_path, monkeypatch, folder):
    paths = _paths(tmp_path)
    payload = _valid_receipt_dict("a", state="queued")
    receipt = inputs.gateway_input_receipt_path(paths, "a")
    io.write_json_file_atomic(receipt, payload)
    hot_file = getattr(paths, folder) / receipt.name
    io.write_json_file_atomic(hot_file, payload["prepared_request"])
    lookups = []
    find_terminal = inputs.gateway_terminal_exists

    def observe_lookup(paths, name):
        lookups.append(name)
        return find_terminal(paths, name)

    monkeypatch.setattr(inputs, "gateway_terminal_exists", observe_lookup)
    summary = inputs.reconcile_gateway_input_receipts(paths, object())
    assert summary["queued"] == 1 and summary["errors"] == 0
    assert lookups == [] and io.read_json_snapshot(hot_file).payload == payload["prepared_request"]


def test_terminal_lookup_still_checks_whether_a_hot_request_appeared(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    io.write_json_file_atomic(paths.terminal / "a.json", {"id": "a", "status": "done"})
    find_terminal = inputs.gateway_terminal_exists

    def publish_hot_during_lookup(paths, name):
        terminal_exists = find_terminal(paths, name)
        assert terminal_exists
        prepared = _valid_receipt_dict("a", state="queued")["prepared_request"]
        io.write_json_file_atomic(paths.processing / name, prepared)
        return terminal_exists

    monkeypatch.setattr(inputs, "gateway_terminal_exists", publish_hot_during_lookup)
    assert not inputs._terminal_request_without_hot(paths, "a")


@pytest.mark.parametrize(("lookup_number", "reason", "expire", "expected_cursor"), [
    (1, "projection_read_deadline", True, "a.json"),
    (2, "projection_read_deadline", True, "b.json"),
    (1, "projection_read_deadline", False, "b.json"),
    (1, "projection_path_access_denied", True, "b.json"),
])
def test_receipt_projection_deadline_keeps_source_or_ack_obligation(
        tmp_path, monkeypatch, lookup_number, reason, expire, expected_cursor):
    paths = _paths(tmp_path)
    _write_receipts(paths, [("consumed", "a"), ("terminal_unknown", "b"), ("queued", "c")])
    terminal = paths.terminal / "b.json"
    io.write_json_file_atomic(terminal, {"id": "b", "status": "done"})
    index = RecoveryPendingIndex(paths.root)
    index.refresh("receipt", paths.root / "input_receipts")
    pending_before = index.page("receipt")
    source = inputs.gateway_input_receipt_path(paths, "b")
    contents = source.read_bytes()
    monotonic = time.monotonic()
    lookup_count = 0
    find_terminal = inputs.gateway_terminal_exists

    def fail_one_lookup(paths, name):
        nonlocal lookup_count, monotonic
        if name == terminal.name:
            lookup_count += 1
            if lookup_count == lookup_number:
                if expire:
                    monotonic += 0.027
                raise inputs.ProjectionReadUnavailableError(
                    "test locator observation", reason=reason, retryable=reason == "projection_read_deadline",
                )
        return find_terminal(paths, name)

    monkeypatch.setattr(time, "monotonic", lambda: monotonic)
    monkeypatch.setattr(inputs, "gateway_terminal_exists", fail_one_lookup)
    summary = inputs.reconcile_gateway_input_receipts(paths, object(), limit=2, deadline=monotonic + 0.025)
    deferral = expire and reason == "projection_read_deadline"
    if deferral:
        assert summary["yielded"] and not summary["last_error"]
        assert summary["errors"] == 0 and summary["pending_ack"] == (lookup_number == 2)
        inputs.raise_if_input_reconcile_unsettled(summary)
    else:
        assert summary["errors"] == 1
        with pytest.raises(inputs.GatewayInputReconcileUnsettledError):
            inputs.raise_if_input_reconcile_unsettled(summary)
        assert summary["last_error"]["reason"] == reason
    assert io.read_json_snapshot(_cursor(paths)).payload["last_name"] == expected_cursor
    assert index.page("receipt") == pending_before[1:]
    assert summary["quarantined"] == 0 and source.read_bytes() == contents
    assert not (paths.inbox / "c.json").exists()

    summary = inputs.reconcile_gateway_input_receipts(paths, object(), limit=2, deadline=monotonic + 0.025)
    assert summary["errors"] == 0 and (paths.inbox / "c.json").is_file()
    assert index.page("receipt") == pending_before[-1:]


def test_initial_receipt_read_lock_defers_and_preserves_the_original_version(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _write_receipts(paths, [("consumed", "a"), ("queued", "b")])
    first = inputs.gateway_input_receipt_path(paths, "a")
    index = RecoveryPendingIndex(paths.root)
    index.refresh("receipt", first.parent)
    pending_before = index.page("receipt")
    monotonic = time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: monotonic)
    held, release = Event(), Event()

    def hold_receipt_lock():
        with shared_json_file_lock(first):
            held.set()
            assert release.wait(5)

    with ThreadPoolExecutor(1) as locker:
        worker = locker.submit(hold_receipt_lock)
        try:
            assert held.wait(5)
            with pytest.raises(BlockingIOError) as caught:
                inputs.read_gateway_input_receipt(paths, "a", blocking=False)
            summary = inputs.reconcile_gateway_input_receipts(paths, object(), deadline=time.monotonic() + 1)
            assert summary["deferred_busy"] == 1 and summary["queued"] == 1
            assert summary["errors"] == summary["pending_ack"] == summary["quarantined"] == 0
            assert caught.value.errno == errno.EBUSY
            assert index.page("receipt") == pending_before
            assert (paths.inbox / "b.json").is_file() and not worker.done()
        finally:
            release.set()
        worker.result(timeout=5)

    summary = inputs.reconcile_gateway_input_receipts(paths, object(), deadline=time.monotonic() + 1)
    assert summary["consumed"] == 1 and summary["errors"] == 0
    assert index.page("receipt") == pending_before[1:]
