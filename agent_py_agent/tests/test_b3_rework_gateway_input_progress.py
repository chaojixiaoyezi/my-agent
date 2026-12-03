"""输入回执对账在确认锁争用与源预算耗尽时仍保存有界进度。"""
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
from agent_py_agent.cli.gateway_loops import _RequestDispatcher
from agent_py_agent.tests.test_pp1118_w2_receipt_diagnostics import _valid_receipt_dict
from agent_py_agent.tests.test_takeover_l03_request_ready_index import _paths


def _write_receipts(paths, states):
    for state, name in states:
        io.write_json_file_atomic(inputs.gateway_input_receipt_path(paths, name), _valid_receipt_dict(name, state=state))


def _cursor(paths):
    return paths.root / "input_receipts" / "state" / "reconcile_cursor.json"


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
        assert index.page("receipt") == before
        if page_number == 0:
            assert summary["pending_ack"] == 1 and not (paths.inbox / "c.json").exists()

    assert all(path.parent == paths.root / "input_receipts" for path in visits)
    assert (paths.inbox / "c.json").is_file()
    assert not list(other.inbox.glob("*.json")) and not _cursor(other).exists()
    assert len(cursor_budgets) == len(pages)
    for blocking, remaining in cursor_budgets:
        assert blocking is False and remaining == pytest.approx(0.025)


def test_source_expiry_before_first_settlement_does_not_advance_cursor(tmp_path, monkeypatch):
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
        summary = inputs.reconcile_gateway_input_receipts(paths, object(), limit=1, deadline=deadline)
    assert summary["yielded"] and summary["checked"] == summary["pending_ack"] == summary["errors"] == 0
    assert not _cursor(paths).exists() and not list(paths.inbox.glob("*.json"))

    summary = inputs.reconcile_gateway_input_receipts(paths, object(), limit=1)
    assert summary["queued"] == 1 and (paths.inbox / "a.json").is_file()
    assert io.read_json_snapshot(_cursor(paths)).payload["last_name"] == "a.json"
