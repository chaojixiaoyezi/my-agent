"""投影读失败不一定有 SQLite 数值码，不能阻塞同轮的输入回执与其它票据。"""
from __future__ import annotations

import sqlite3
from dataclasses import asdict
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import inbox_fairness as inbox
from agent_py_agent.agent.gateway_parts import input_delivery_service as delivery
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.loop_health import loop_health
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex
from agent_py_agent.agent.gateway_parts.request_owner_binding import REQUEST_OWNER_KEY
from agent_py_agent.agent.io.projection_read_error import ProjectionReadUnavailableError
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.cli.gateway_loops import _RequestDispatcher


@pytest.fixture(autouse=True)
def _legacy_file_mode():
    with kept_files.writable_process_scope(False):
        yield


@pytest.fixture(params=[OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "fixture")],
                ids=["local", "feishu"])
def owner(request):
    return request.param


def _paths(root, count=1, wait=2.0):
    policy = inbox.GatewayInboxPolicy(count, count, 0, 0, return_wait_seconds=wait)
    paths = gateway_paths_from_root(root, inbox_policy=policy)
    ensure_gateway_folders(paths)
    return paths


def _payload(key, owner):
    return {"id": key, "kind": "ask", "goal": "synthetic", REQUEST_OWNER_KEY: asdict(owner),
            "metadata": {"client_input_digest": key}}


def _expire(paths):
    with inbox._connect(paths) as db:
        db.execute("UPDATE inbox_reservations SET process_start=NULL, probe_at=0")


def _tickets(paths):
    with inbox._connect(paths) as db:
        return db.execute("SELECT request_id, ticket, probe_at FROM inbox_reservations ORDER BY probe_at").fetchall()


def _warnings(caplog):
    return [r.getMessage() for r in caplog.records if "GATEWAY_INBOX_RECHECK_DEFERRED" in r.getMessage()]


def test_expired_ledger_projection_still_acknowledges_independent_input(tmp_path, owner, caplog):
    paths = _paths(tmp_path / "gateway")
    payload = _payload("processing", owner)
    with inbox.reserve_gateway_inbox(paths, payload, source="request"):
        write_json_file_atomic(paths.processing / "processing.json", payload)
    _expire(paths)
    before = _tickets(paths)
    prepared = _payload("independent", owner)
    receipt = delivery.GatewayInputReceipt(
        request_id="independent", client_input_digest="independent", client_message_id="independent",
        prepared_request=prepared, prepared_payload_digest=delivery._prepared_payload_digest(prepared),
        guidance_dedupe_key="independent", state="consumed",
    )
    write_json_file_atomic(delivery.gateway_input_receipt_path(paths, receipt.request_id), receipt.to_dict())
    index = RecoveryPendingIndex(paths.root)
    assert len(index.page("receipt")) == 1
    worker = object.__new__(_RequestDispatcher)
    worker.bootstrap_agent = SimpleNamespace(config=SimpleNamespace(retention_scan_slice_ms=5000))
    # 只耗尽入箱探测预算，走真实只读连接的截止转换；回执拥有独立预算。
    worker.paths = _paths(paths.root, wait=0.0)
    summary = worker._reconcile_inputs_once(yield_to_dispatch=False)
    assert summary["checked"] == summary["consumed"] == 1 and summary["errors"] == 0
    assert not index.page("receipt")
    worker._reconcile_inputs_once(yield_to_dispatch=False)
    assert _tickets(paths) == before
    warnings = _warnings(caplog)
    assert len(warnings) == 1 and "reason=projection_read_deadline" in warnings[0]
    worker.paths = paths
    worker._reconcile_inputs_once(yield_to_dispatch=False)
    assert not _tickets(paths)


def test_one_unverified_receipt_retains_only_its_own_ticket(tmp_path, owner, monkeypatch, caplog):
    paths = _paths(tmp_path / "gateway", count=2)
    bad, good = _payload("first", owner), _payload("second", owner)
    with inbox.reserve_gateway_inbox(paths, bad, source="receipt"):
        pass
    with inbox.reserve_gateway_inbox(paths, good, source="request"):
        write_json_file_atomic(paths.processing / "second.json", good)
    with inbox._connect(paths) as db:
        db.execute("UPDATE inbox_reservations SET probe_at=CASE request_id WHEN 'first' THEN 0 ELSE 1 END")
    first = _tickets(paths)[0]

    def unavailable(*args, **kwargs):
        raise ProjectionReadUnavailableError("private-fixture", reason="projection_file_missing")

    with monkeypatch.context() as patch:
        patch.setattr(delivery, "read_gateway_input_receipt", unavailable)
        inbox.reconcile_gateway_inbox(paths, limit=8, slice_ms=2000)
    (kept,) = _tickets(paths)
    assert kept[:2] == first[:2] and kept[2] > 1
    warnings = _warnings(caplog)
    assert len(warnings) == 1 and "reason=projection_file_missing" in warnings[0]
    assert "private-fixture" not in caplog.text
    write_json_file_atomic(paths.processing / "first.json", bad)
    _expire(paths)
    inbox.reconcile_gateway_inbox(paths, limit=8, slice_ms=2000)
    assert not _tickets(paths)


@pytest.mark.parametrize(("code", "busy"), [
    (None, False), ("5", False), (sqlite3.SQLITE_IOERR, False),
    (sqlite3.SQLITE_BUSY_SNAPSHOT, True), (sqlite3.SQLITE_LOCKED_SHAREDCACHE, True),
])
@pytest.mark.parametrize("operation", ["recheck", "admission"])
def test_ledger_failure_class(tmp_path, monkeypatch, caplog, code, busy, operation):
    paths = _paths(tmp_path / "gateway")
    owner = OwnerIdentity.local_main()
    with inbox.reserve_gateway_inbox(paths, _payload("full", owner), source="request"):
        pass
    error = ProjectionReadUnavailableError("private-fixture", sqlite_errorcode=code)

    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(inbox, "_reap_page", fail)
    if operation == "admission":
        with pytest.raises(inbox.GatewayInboxRefused) as caught:
            with inbox.reserve_gateway_inbox(paths, _payload("next", owner), source="request"):
                pytest.fail("unverified capacity must not be admitted")
        assert caught.value.error_code == ("GATEWAY_INBOX_ADMISSION_BUSY" if busy else "GATEWAY_INBOX_ADMISSION_UNAVAILABLE")
        assert caught.value.__cause__ is error
        return

    before = loop_health.snapshot()
    assert inbox.reconcile_gateway_inbox(paths, limit=8, slice_ms=2000) is None
    after = loop_health.snapshot()
    assert after["dispatch_tick_errors"] - before["dispatch_tick_errors"] == int(not busy)
    assert after["loop_deferral_counts"].get("dispatcher", 0) == (
        before["loop_deferral_counts"].get("dispatcher", 0) + int(busy)
    )
    if not busy:
        assert after["last_dispatch_tick_error"]["type"] == type(error).__name__
        assert "private-fixture" not in after["last_dispatch_tick_error"]["message"]
    assert len(_warnings(caplog)) == 1 and "private-fixture" not in caplog.text
