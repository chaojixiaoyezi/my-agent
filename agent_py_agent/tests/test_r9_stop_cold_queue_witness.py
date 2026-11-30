"""停止只以首次捕获的队列身份为目标，旧索引的启动缺口单独核实。"""

import sqlite3
import time
from contextlib import contextmanager

import pytest

from agent_py_agent.agent.gateway_parts import (
    control_service,
    request_active_index,
    stop_convergence,
)
from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.recovery_pending_index import (
    ProjectionReadUnavailableError,
    private_projection_connection,
)
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.tests.test_gateway_delegated_scope_contract import _gateway, _post


@pytest.fixture
def cold_queue(tmp_path, monkeypatch):
    with _gateway(tmp_path, monkeypatch) as (server, agent, paths):
        ensure_gateway_folders(paths)

        def ask(conversation, label):
            status, body = _post(server, agent, "/ask", {
                "conversation_id": conversation, "prompt": "原请求测试", "metadata": {"message_id": label},
            }, conversation=conversation)
            assert status == 202, body
            return body["request_id"]

        original = ask("c-1", "original")
        database = request_active_index._database(paths.inbox)
        # 真数据库保留，在本用例重设唯一的进程内启动游标。后台启动被暂停，测试随后运行原维护。
        monkeypatch.setitem(request_active_index._PASSES, str(database), request_active_index._Pass())
        monkeypatch.setattr(request_active_index, "wake_active_index_after_failure", lambda _inbox: None)
        scope = control_service.GatewayControlScope("u-1", "feishu", "c-1", resolved_owner=OwnerIdentity.local_main())
        yield paths, database, scope, original, ask


def test_cold_inventory_keeps_original_and_waits_for_reconciliation(cold_queue, monkeypatch):
    paths, _, scope, original, ask = cold_queue
    old_stamps = control_service._stop_spool_stamps
    siblings = []

    def stamp_and_publish(folders):
        stamp = old_stamps(folders)
        if not siblings:
            siblings.append(ask("another-session", "peer"))
        return stamp

    monkeypatch.setattr(control_service, "_stop_spool_stamps", stamp_and_publish)
    records, complete, witness = control_service._stop_queue_report(paths, scope, 64)
    assert [item.payload["id"] for item in records] == [original]
    assert complete and witness["cold"] is True
    assert set(witness["names"]) == {f"{original}.json", f"{siblings[0]}.json"}

    shards = control_service._stop_queue_shards(scope)
    status = request_active_index.read_active_shards(paths.inbox, shards, limit=64)
    assert status.gap == "STATUS_ACTIVE_INDEX_REBUILDING" and not status.names
    assert control_service.verify_frozen_stop_queue_coverage(paths, scope, witness, 64) is None
    while request_active_index.reconcile_active_slice(paths.inbox, wait=True):
        pass
    assert control_service.verify_frozen_stop_queue_coverage(paths, scope, witness, 64) is True


def test_equal_cold_frontier_is_not_proof_and_a_new_generation_cannot_promote(cold_queue):
    paths, database, scope, original, _ = cold_queue
    records, complete, witness = control_service._stop_queue_report(paths, scope, 64)
    assert [item.payload["id"] for item in records] == [original] and complete
    assert request_active_index.read_active_frontiers(paths.inbox, control_service._stop_queue_shards(scope)) == (
        witness["generation"], tuple(witness["frontiers"]),
    )
    assert control_service.verify_frozen_stop_queue_coverage(paths, scope, witness, 64) is None
    with private_projection_connection(database) as db:
        db.execute("UPDATE active_coverage SET generation='another-generation' WHERE id=1")
    assert control_service.verify_frozen_stop_queue_coverage(paths, scope, witness, 64) is False


@pytest.mark.parametrize("damage", ["missing", "unreadable", "duplicate"])
def test_ambiguous_indexed_original_cannot_be_hidden_by_later_inventory(cold_queue, damage):
    paths, _, scope, original, _ = cold_queue
    pending = paths.inbox / f"{original}.json"
    if damage == "missing":
        pending.unlink()
    elif damage == "unreadable":
        pending.write_text("{truncated", encoding="utf-8")
    else:
        (paths.processing / pending.name).write_bytes(pending.read_bytes())
    records, complete, witness = control_service._stop_queue_report(paths, scope, 64)
    assert not records and not complete and witness is None


def test_new_same_scope_candidate_is_not_selected_or_used_as_evidence(cold_queue, monkeypatch):
    paths, _, scope, original, ask = cold_queue
    old_stamps = control_service._stop_spool_stamps
    late = []

    def stamp_and_publish(folders):
        stamp = old_stamps(folders)
        if not late:
            late.append(ask("c-1", "later-same-session"))
        return stamp

    monkeypatch.setattr(control_service, "_stop_spool_stamps", stamp_and_publish)
    records, complete, witness = control_service._stop_queue_report(paths, scope, 64)
    assert [item.payload["id"] for item in records] == [original]
    assert not complete and witness is None
    assert (paths.inbox / f"{late[0]}.json").is_file()


def test_reconciliation_cannot_certify_an_unseen_same_scope_candidate(cold_queue):
    paths, _, scope, original, ask = cold_queue
    records, complete, witness = control_service._stop_queue_report(paths, scope, 64)
    assert [item.payload["id"] for item in records] == [original] and complete
    late = ask("c-1", "later-same-session")
    while request_active_index.reconcile_active_slice(paths.inbox, wait=True):
        pass
    assert control_service.verify_frozen_stop_queue_coverage(paths, scope, witness, 64) is False
    assert witness["names"] == [f"{original}.json"] and (paths.inbox / f"{late}.json").is_file()


def test_first_stop_retries_typed_index_pressure_until_the_first_readable_snapshot(cold_queue, monkeypatch):
    paths, _, scope, original, _ = cold_queue
    while request_active_index.reconcile_active_slice(paths.inbox, wait=True):
        pass
    calls = []
    busy = sqlite3.OperationalError("database is locked")
    busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
    deadline = time.monotonic() + stop_convergence.STOP_FIRST_CONVERGENCE_WAIT_SECONDS

    @contextmanager
    def transient_connection(path, **options):
        calls.append(options["deadline"])
        if len(calls) == 1:
            raise ProjectionReadUnavailableError("control FD quota", reason="control_fd_capacity", retryable=True)
        if len(calls) == 2:
            raise busy
        with private_projection_connection(path, **options) as db:
            yield db

    monkeypatch.setattr(request_active_index, "private_projection_connection", transient_connection)

    def no_spool(*args, **kwargs):
        pytest.fail("停止仍有等待预算时不应退回全目录枚举")

    monkeypatch.setattr(control_service, "_stop_spool_inventory", no_spool)
    records, complete, witness = control_service._stop_queue_report(paths, scope, 64, deadline=deadline)
    assert [item.payload["id"] for item in records] == [original]
    assert complete and witness is None
    assert calls[:3] == [None, deadline, deadline]

    calls.clear()
    status = request_active_index.read_active_shards(paths.inbox, control_service._stop_queue_shards(scope), limit=64)
    assert status.gap == "STATUS_ACTIVE_INDEX_UNREADABLE" and len(calls) == 2
    assert calls[0] is None and calls[1] < deadline


@pytest.mark.parametrize("retryable", [True, False], ids=["expired", "unverified"])
def test_unavailable_first_capture_keeps_unstable_original_scope_unverified(cold_queue, monkeypatch, retryable):
    paths, _, scope, original, ask = cold_queue
    deadlines, siblings = [], []
    old_stamps = control_service._stop_spool_stamps

    @contextmanager
    def denied_connection(path, **options):
        deadlines.append(options["deadline"])
        raise ProjectionReadUnavailableError("projection read unverified", retryable=retryable)
        yield

    def stamp_and_publish(folders):
        stamp = old_stamps(folders)
        if not siblings:
            siblings.append(ask("another-session", "peer"))
        return stamp

    monkeypatch.setattr(request_active_index, "private_projection_connection", denied_connection)
    monkeypatch.setattr(control_service, "_stop_spool_stamps", stamp_and_publish)
    wait = 0 if retryable else stop_convergence.STOP_FIRST_CONVERGENCE_WAIT_SECONDS
    records, complete, witness = control_service._stop_queue_report(paths, scope, 64, deadline=time.monotonic() + wait)
    assert [item.payload["id"] for item in records] == [original]
    assert not complete and witness is None and deadlines == [None]
    assert (paths.inbox / f"{siblings[0]}.json").is_file()
