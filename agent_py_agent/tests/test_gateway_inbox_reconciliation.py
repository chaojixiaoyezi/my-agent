"""输入维护独立归还已确认的入箱票据，不等下一次拒绝。"""

import logging
import subprocess
import sys
import time
from dataclasses import asdict
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import inbox_fairness as inbox
from agent_py_agent.agent.gateway_parts import queue_service
from agent_py_agent.agent.gateway_parts.durable_commit import terminal_confirmation_path
from agent_py_agent.agent.gateway_parts.io import write_gateway_request, write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.request_owner_binding import REQUEST_OWNER_KEY
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.cli.gateway_loop_backoff import LoopErrorBackoff


@pytest.fixture
def dispatcher(tmp_path):
    with kept_files.writable_process_scope(False):
        worker = object.__new__(loops._RequestDispatcher)
        worker.paths = gateway_paths_from_root(
            tmp_path / "gateway", inbox_policy=inbox.GatewayInboxPolicy(1, 1, 0, 0),
        )
        queue_service.ensure_gateway_folders(worker.paths)
        worker.bootstrap_agent = SimpleNamespace(config=SimpleNamespace())
        worker._reconcile_backoff = LoopErrorBackoff()
        yield worker


def _request(owner):
    return {"id": "ask", "kind": "ask", "channel": owner.provider, "user_id": owner.owner_id,
            REQUEST_OWNER_KEY: asdict(owner), "prompt": "合成请求"}


def _stock(paths, *, expire=False):
    with inbox._connect(paths) as conn:
        if expire:
            conn.execute("UPDATE inbox_reservations SET probe_at=0")
        rows = conn.execute("SELECT ticket, size FROM inbox_reservations").fetchall()
        usage = conn.execute("SELECT units, bytes FROM inbox_usage").fetchall()
        assert usage == ([(1, rows[0][1])] * 2 if rows else [])
        return rows


def _finish(paths, claim):
    result = queue_service.archive_request(
        paths, claim.path, paths.done, claim.request_id,
        expected_execution_attempt_id=claim.execution_attempt_id, expected_lease_epoch=claim.lease_epoch,
        terminal_response={"id": claim.request_id, "ok": True, "status": "done", "response": "已完成"},
    )
    assert result.terminal_committed, result
    return result.terminal_path


@pytest.mark.parametrize("owner", [OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "ou_example")],
                         ids=["local-main", "feishu"])
def test_failed_claim_refund_wakes_and_frees_before_probe(dispatcher, monkeypatch, owner):
    paths = dispatcher.paths
    pending = write_gateway_request(paths, _request(owner))
    stock = _stock(paths)
    attempts = []

    def busy_once(*args):
        attempts.append(args[1])
        raise BlockingIOError

    def busy_proof(path):
        if path == paths.processing / pending.name:
            raise OSError
        return regular(path)

    regular = inbox._is_regular
    lanes = loops._DispatcherMaintenanceLanes(dispatcher)
    woken = []

    def step():
        try:
            with monkeypatch.context() as patch:
                patch.setattr(inbox, "_remove", busy_once)
                claim = queue_service.claim_request(paths, pending)
            woken.append(lanes._reconcile_wake.is_set())
            assert claim is not None and _stock(paths) == stock
            # 在途文件不可读时，仍须保留票据并等待终态唤醒。
            with monkeypatch.context() as patch:
                patch.setattr(inbox, "_is_regular", busy_proof)
                dispatcher._reconcile_lane_step()
            assert _stock(paths) == stock
            lanes._reconcile_wake.clear()
            _finish(paths, claim)
            woken.append(lanes._reconcile_wake.is_set())
            return dispatcher._reconcile_lane_step()
        finally:
            lanes._stop.set()

    lanes._run(loops._RECONCILE_SITE, step)
    assert attempts == ["ask"]
    assert _stock(paths) == []
    assert woken == [True, True]


def test_periodic_reconciliation_needs_confirmed_terminal_and_current_ticket(dispatcher, monkeypatch):
    paths = dispatcher.paths
    payload = _request(OwnerIdentity.provider_user("feishu", "ou_example"))
    pending = write_gateway_request(paths, payload)
    stock = _stock(paths, expire=True)
    dispatcher._reconcile_lane_step()
    assert _stock(paths) == stock and pending.exists()
    with monkeypatch.context() as patch:
        # 模拟进程在领取后、登记归还提示前退出。
        patch.setattr(queue_service, "release_gateway_inbox", lambda *_: None)
        claim = queue_service.claim_request(paths, pending)
    _stock(paths, expire=True)
    dispatcher._reconcile_lane_step()
    assert not _stock(paths) and claim.path.exists()
    # 回队另行计费，用新票验证没有终态持久确认时不能归还。
    claim.path.replace(pending)
    assert inbox.track_gateway_inbox_requeue(paths, payload)
    requeued = _stock(paths)
    assert requeued[0][0] != stock[0][0]
    stock = requeued
    with monkeypatch.context() as patch:
        patch.setattr(queue_service, "release_gateway_inbox", lambda *_: None)
        claim = queue_service.claim_request(paths, pending)
    terminal = _finish(paths, claim)
    marker = terminal_confirmation_path(terminal)
    saved = marker.read_bytes()
    marker.unlink()
    _stock(paths, expire=True)
    dispatcher._reconcile_lane_step()
    assert _stock(paths) == stock
    marker.write_bytes(saved)
    _stock(paths, expire=True)
    connect = inbox._connect

    def requeue_before_write(*args, **kwargs):
        if kwargs.get("respect_request_deadline") is False:
            monkeypatch.setattr(inbox, "_connect", connect)
            write_json_file_atomic(pending, payload)
            assert inbox.track_gateway_inbox_requeue(paths, payload)
        return connect(*args, **kwargs)

    monkeypatch.setattr(inbox, "_connect", requeue_before_write)
    dispatcher._reconcile_lane_step()
    assert pending.exists() and _stock(paths)[0][0] != stock[0][0]


def test_aborted_return_survives_busy_first_maintenance_slice(dispatcher, monkeypatch):
    paths = dispatcher.paths
    payload = _request(OwnerIdentity.provider_user("feishu", "ou_example"))

    def busy(*args, **kwargs):
        raise BlockingIOError

    with monkeypatch.context() as patch:
        patch.setattr(inbox, "_remove", busy)
        with pytest.raises(RuntimeError, match="cancelled"), inbox.reserve_gateway_inbox(paths, payload, source="request"):
            raise RuntimeError("cancelled")
    ticket = _stock(paths)[0][0]
    with monkeypatch.context() as patch:
        patch.setattr(inbox, "_connect", busy)
        dispatcher._reconcile_lane_step()
    assert _stock(paths) and ticket in inbox._ABORTED_TICKETS
    dispatcher._reconcile_lane_step()
    assert not _stock(paths) and ticket not in inbox._ABORTED_TICKETS


@pytest.mark.parametrize("owner", [OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "ou_example")],
                         ids=["local-main", "feishu"])
@pytest.mark.parametrize("state", ["processing", "orphan"])
def test_first_due_pass_restores_saturated_admission(dispatcher, monkeypatch, owner, state):
    paths = dispatcher.paths
    payload = _request(owner)
    if state == "processing":
        pending = write_gateway_request(paths, payload)

        def busy(*args):
            raise BlockingIOError

        with monkeypatch.context() as patch:
            patch.setattr(inbox, "_remove", busy)
            claim = queue_service.claim_request(paths, pending)
        assert claim is not None and claim.path.exists() and not pending.exists()
    else:
        # 持久预约后、首次写文件前退出。使用已经回收的本次子进程身份。
        with inbox.reserve_gateway_inbox(paths, payload, source="request"):
            pass
        with subprocess.Popen([sys.executable, "-c", "pass"]) as child:
            assert child.wait() == 0
        with inbox._connect(paths) as conn:
            conn.execute("UPDATE inbox_reservations SET pid=?, process_start=NULL", (child.pid,))

    original = _stock(paths, expire=True)
    assert original
    dispatcher._reconcile_lane_step()
    after_step = _stock(paths)
    assert write_gateway_request(paths, dict(payload, id="next")).exists()
    assert not after_step and _stock(paths)[0][0] != original[0][0]
    if state == "processing":
        assert claim.path.exists()


@pytest.mark.parametrize("complete", [True, False], ids=["confirmed", "interrupted"])
def test_slice_boundary_preserves_proof_or_active_retry(dispatcher, monkeypatch, complete):
    paths = dispatcher.paths
    payload = _request(OwnerIdentity.provider_user("feishu", "ou_example"))
    pending = write_gateway_request(paths, payload)
    with monkeypatch.context() as patch:
        patch.setattr(queue_service, "release_gateway_inbox", lambda *_: None)
        claim = queue_service.claim_request(paths, pending)
    _finish(paths, claim)
    inbox._schedule_return(paths, payload["id"])
    probe = inbox._reservation_left_inbox
    now = time.monotonic()
    seen = []

    def last_read(*args, **kwargs):
        nonlocal now
        result = probe(*args, **kwargs)
        seen.append(result)
        now = args[-1] + 0.001
        if not complete:
            raise BlockingIOError
        return result

    with monkeypatch.context() as patch:
        patch.setattr(inbox, "time", SimpleNamespace(monotonic=lambda: now, time=time.time))
        patch.setattr(inbox, "_reservation_left_inbox", last_read)
        inbox.reconcile_gateway_inbox(paths, limit=8, slice_ms=75)
    assert seen == [True]
    if not complete:
        assert _stock(paths)
        inbox.reconcile_gateway_inbox(paths, limit=8, slice_ms=75)
    assert not _stock(paths)


def test_oldest_passive_marker_evicted_and_success_clears_watch(dispatcher, monkeypatch):
    from agent_py_agent.agent.gateway_parts import request_event_hub

    paths = gateway_paths_from_root(dispatcher.paths.root, inbox_policy=inbox.GatewayInboxPolicy(2, 2, 0, 0))
    wakes = []
    monkeypatch.setattr(request_event_hub, "publish_request_wake", lambda *_: wakes.append(True))
    monkeypatch.setattr(inbox, "_ABORTED_TICKETS_LIMIT", 3)
    payload = _request(OwnerIdentity.provider_user("feishu", "ou_example"))
    for key in ("old", "ask"):
        write_gateway_request(paths, dict(payload, id=key))
        inbox._schedule_return(paths, key)
        inbox.reconcile_gateway_inbox(paths, limit=8, slice_ms=75)

    inbox._schedule_return(paths, "active")
    inbox._schedule_return(paths, "new")
    wakes.clear()
    inbox.note_inbox_terminal(paths, "old")
    old = len(wakes)
    inbox.note_inbox_terminal(paths, "ask")
    before = len(wakes)
    assert queue_service.claim_request(paths, paths.inbox / "ask.json") is not None
    wakes.clear()
    inbox.note_inbox_terminal(paths, "ask")
    assert (old, before, len(wakes)) == (0, 1, 0)


@pytest.mark.parametrize("new_wake", [False, True])
def test_successful_release_only_clears_observed_hint(dispatcher, monkeypatch, new_wake):
    from agent_py_agent.agent.gateway_parts import request_event_hub

    paths = dispatcher.paths
    pending = write_gateway_request(paths, _request(OwnerIdentity.provider_user("feishu", "ou_example")))
    inbox._schedule_return(paths, "ask")
    inbox.reconcile_gateway_inbox(paths, limit=8, slice_ms=75)
    remove = inbox._remove

    def finish(*args):
        remove(*args)
        if new_wake:
            inbox._schedule_return(paths, "ask")

    monkeypatch.setattr(inbox, "_remove", finish)
    assert queue_service.claim_request(paths, pending) is not None and not _stock(paths)
    wakes = []
    monkeypatch.setattr(request_event_hub, "publish_request_wake", lambda *_: wakes.append(True))
    inbox.note_inbox_terminal(paths, "ask")
    assert bool(wakes) is new_wake


@pytest.mark.parametrize("failure", ["busy", "schema"])
def test_persistent_ledger_failure_warns_once_and_allows_idle(dispatcher, monkeypatch, caplog, failure):
    paths = dispatcher.paths
    pending = write_gateway_request(paths, _request(OwnerIdentity.provider_user("feishu", "ou_example")))

    def busy(*args, **kwargs):
        raise BlockingIOError

    with monkeypatch.context() as patch:
        if failure == "busy":
            patch.setattr(inbox, "_connect", busy)
        else:
            with inbox._connect(paths) as conn:
                conn.execute("PRAGMA user_version=99")
        waits = [dispatcher._reconcile_lane_step() for _ in range(3)]
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING
                and "GATEWAY_INBOX_RECHECK_DEFERRED" in r.getMessage()]
    assert len(warnings) == 1
    assert all(isinstance(wait, loops.LaneIdle) and wait.due_seconds is None for wait in waits)
    assert pending.exists()
