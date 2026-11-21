"""Phase 1.6 运行时回归。"""
from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace

from agent_py_agent.agent.concurrency import lease_scheduler
from agent_py_agent.agent.gateway_parts import lease_service
from agent_py_agent.agent.gateway_parts.io import (
    gateway_turn_transition,
    locked_file_transition,
    write_json_file,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root


def _processing(root: Path, name: str) -> Path:
    path = root / "processing" / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    with gateway_turn_transition(gateway_paths_from_root(root), name):
        write_json_file(path, {
            "id": name, "status": "processing", "lease_owner": "test-owner",
            "execution_attempt_id": "attempt", "lease_epoch": 1,
        })
    return path


def _start(home: Path, path: Path):
    agent = SimpleNamespace(
        home_paths=SimpleNamespace(owner_home_dir=home),
        config=SimpleNamespace(gateway_processing_timeout_seconds=1.2),
    )
    return lease_service.start_lease_heartbeat(
        agent, path, request_id=path.stem, worker_id="test-owner", execution_attempt_id="attempt", lease_epoch=1,
    )


def test_eight_blocked_renewals_leave_other_owners_capacity(tmp_path, monkeypatch):
    release = threading.Event()
    all_entered = threading.Event()
    references = []
    lock = threading.Lock()
    entered = set()
    original = lease_service.refresh_processing_lease_report

    def renew(path, **kwargs):
        if path.stem.startswith("blocked-"):
            with lock:
                entered.add(threading.current_thread().name)
                if len(entered) == 8:
                    all_entered.set()
            assert release.wait(5.0)
        return original(path, **kwargs)

    monkeypatch.setattr(lease_service, "refresh_processing_lease_report", renew)
    try:
        for number in range(8):
            references.append(_start(tmp_path / "a", _processing(tmp_path, f"blocked-{number}")))
        assert all_entered.wait(2.0)
        others = [_processing(tmp_path, "owner-b"), _processing(tmp_path, "owner-c")]
        for path in others:
            references.append(_start(tmp_path / path.stem, path))
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if all('"lease_heartbeat_at"' in path.read_text() for path in others):
                break
            time.sleep(0.01)
        assert all('"lease_heartbeat_at"' in path.read_text() for path in others)
        assert not release.is_set()
        assert lease_scheduler.renewal_executor_snapshot()["queued"] == 0
    finally:
        for stop, _ in references:
            stop.set()
        release.set()
        for _, heartbeat in references:
            heartbeat.join(5.0)


def test_request_sidecar_busy_is_unknown_with_bounded_retry(tmp_path):
    path = _processing(tmp_path, "busy-lease")
    started = threading.Event()
    release = threading.Event()

    def holder():
        with locked_file_transition(path):
            started.set()
            assert release.wait(5)

    handle = threading.Thread(target=holder)
    handle.start()
    assert started.wait(2.0)
    before = lease_scheduler.renewal_executor_snapshot()
    stop, heartbeat = _start(tmp_path / "owner", path)
    try:
        limit = time.monotonic() + 2.0
        while time.monotonic() < limit:
            if lease_scheduler.renewal_executor_snapshot()["retry_exhausted"] > before["retry_exhausted"]:
                break
            time.sleep(0.01)
        assert lease_scheduler.renewal_executor_snapshot()["retry_exhausted"] > before["retry_exhausted"]
        assert heartbeat.is_alive()
        assert '"lease_heartbeat_at"' not in path.read_text()
        release.set()
        limit = time.monotonic() + 2.0
        while time.monotonic() < limit and '"lease_heartbeat_at"' not in path.read_text():
            time.sleep(0.01)
        assert '"lease_heartbeat_at"' in path.read_text()
    finally:
        stop.set()
        release.set()
        handle.join(5.0)
        heartbeat.join(5.0)


def test_cancelled_work_releases_queue_capacity_and_never_runs():
    pool = lease_scheduler._FairRenewalExecutor(
        max_workers=2, owner_workers=1, max_queued=2, owner_queue=1, idle_seconds=0.1,
    )
    entered, release = threading.Event(), threading.Event()

    def block():
        entered.set()
        assert release.wait(5)

    def must_not_run():
        raise AssertionError("cancelled renewal started")

    inflight = pool.try_submit("owner-a", block)
    assert inflight is not None and entered.wait(2)
    try:
        queued = pool.try_submit("owner-a", must_not_run)
        assert queued is not None
        assert pool.try_submit("owner-a", must_not_run) is None
        assert queued.cancel()
        replacement = pool.try_submit("owner-a", lambda: 42)
        assert replacement is not None
        unrelated = pool.try_submit("owner-b", lambda: "isolated")
        assert unrelated is not None and unrelated.result(2) == "isolated"
    finally:
        release.set()
        inflight.result(5)
    assert replacement.result(5) == 42
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and pool.snapshot()["workers"]:
        time.sleep(0.01)
    assert pool.snapshot()["workers"] == pool.snapshot()["queued"] == pool.snapshot()["owners"] == 0


def test_claim_busy_keeps_original_lease_and_terminal_fence(tmp_path):
    import json

    from agent_py_agent.agent.conversation.run_claim import ConversationRunClaimHeartbeat
    from agent_py_agent.agent.conversation.store import ConversationStore

    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.create(canonical_user_id="renew-owner", owner_id="renew-owner")
    claim = store.claims.acquire({
        "thread_id": thread.thread_id, "task_id": "renew-task", "reason": "renew", "lease_seconds": 30,
    })
    assert claim is not None
    claim_path = store.storage.background_claim_path(thread.thread_id)
    holder_entered, release = threading.Event(), threading.Event()

    def hold():
        with locked_file_transition(claim_path):
            holder_entered.set()
            assert release.wait(5)

    lock_holder = threading.Thread(target=hold)
    lock_holder.start()
    heartbeat = ConversationRunClaimHeartbeat({
        "store": store, "thread_id": thread.thread_id, "claim_id": claim["claim_id"],
        "lease_seconds": 30, "interval_seconds": 0.2,
    })
    try:
        assert holder_entered.wait(2)
        old = json.loads(claim_path.read_bytes())
        before = lease_scheduler.renewal_executor_snapshot()["retry_exhausted"]
        heartbeat.start()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and lease_scheduler.renewal_executor_snapshot()["retry_exhausted"] == before:
            time.sleep(0.01)
        assert lease_scheduler.renewal_executor_snapshot()["retry_exhausted"] > before
        assert json.loads(claim_path.read_bytes()) == old
        assert heartbeat.is_alive()
        release.set()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and json.loads(claim_path.read_bytes()) == old:
            time.sleep(0.01)
        assert json.loads(claim_path.read_bytes())["heartbeat_at"] > old["heartbeat_at"]
        heartbeat.stop()
        finished = store.claims.finish({
            "thread_id": thread.thread_id, "claim_id": claim["claim_id"], "status": "cancelled",
        })
        assert finished is not None and finished["status"] == "cancelled"
        terminal_bytes = claim_path.read_bytes()
        heartbeat.start()
        assert not heartbeat.is_alive()
        assert claim_path.read_bytes() == terminal_bytes
    finally:
        release.set()
        heartbeat.stop()
        lock_holder.join(5)


def test_live_legacy_record_without_turn_inode_remains_unknown_and_recovers(tmp_path):
    path = tmp_path / "processing" / "legacy.json"
    path.parent.mkdir()
    write_json_file(path, {"id": path.stem, "status": "processing", "execution_attempt_id": "old", "lease_epoch": 1})
    paths = gateway_paths_from_root(tmp_path)
    touch = lease_service.refresh_processing_lease_report

    original = path.read_bytes()
    assert touch(path, request_id=path.stem, execution_attempt_id="old", lease_epoch=1).outcome == "busy_unknown"
    assert not (paths.root / "turn_transitions").exists()
    assert path.read_bytes() == original

    # 原 T 的持有者可以合法恢复/重新接管，旧代次仍不可续租。
    with gateway_turn_transition(paths, path.stem):
        write_json_file(path, {"id": path.stem, "status": "processing", "execution_attempt_id": "new", "lease_epoch": 2})
    replacement = path.read_bytes()
    assert touch(path, request_id=path.stem, execution_attempt_id="old", lease_epoch=1).outcome == "fenced"
    assert path.read_bytes() == replacement
    assert touch(path, request_id=path.stem, execution_attempt_id="new", lease_epoch=2).outcome == "renewed"


def test_late_renewal_does_not_create_missing_terminal_turn_lock(tmp_path):
    paths = gateway_paths_from_root(tmp_path)
    name = "retired"
    terminal = paths.terminal / f"{name}.json"
    terminal.parent.mkdir(parents=True)
    write_json_file(terminal, {"id": name, "status": "done", "execution_attempt_id": "old", "lease_epoch": 1})
    original = terminal.read_bytes()
    report = lease_service.refresh_processing_lease_report(
        paths.processing / terminal.name, request_id=name, execution_attempt_id="old", lease_epoch=1,
    )
    assert report.outcome == "fenced"
    assert not (paths.root / "turn_transitions").exists()
    assert terminal.read_bytes() == original
