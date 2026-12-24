"""同一启动锁内的旧代排空证明、清退和迟到回放。"""

import hashlib
import json
import os
import subprocess
import sys
import threading
from contextvars import copy_context

import pytest

from agent_py_agent.agent.gateway_parts.daemon_metadata import build_process_identity
from agent_py_agent.agent.gateway_parts.io import (
    gateway_lock_retirement_scope,
    gateway_lock_writers_drained,
    gateway_turn_transition,
    read_json_snapshot,
    retire_gateway_turn_transition,
    try_gateway_turn_transition,
    write_json_file_atomic,
)
from agent_py_agent.agent.gateway_parts.owner_retention import (
    _publish_receipt_segment,
    lookup_sealed_receipt,
    retire_archived_gateway_turn_locks_slice,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import claim_request
from agent_py_agent.agent.gateway_parts.recovery import (
    _clear_processing_lease,
    recover_gateway_processing_requests,
)
from agent_py_agent.agent.gateway_parts.request_client import GatewayAskParams, submit_gateway_ask
from agent_py_agent.agent.gateway_parts.standalone_lifecycle import standalone_lifecycle_guard
from agent_py_agent.agent.gateway_parts.standalone_stop import STANDALONE_STOP_SCHEMA
from agent_py_agent.agent.user_space import kept_files

KEPT_VIEW = False


@pytest.fixture(autouse=True)
def _legacy_disk_layout():
    with kept_files.writable_process_scope(False):
        yield


def _write_stop_fact(paths, *, identity, blockers=()):
    fact = {
        "root": str(paths.root), "started_at": 1.0, "status": "stopped",
        "termination_kind": "planned_stop", "process_identity": identity,
        "schema_version": STANDALONE_STOP_SCHEMA, "blockers": list(blockers),
        "cleanup": {"drain_complete": True, "alive_threads": [], "surviving_background_sessions": 0},
        "sources": {"digest": "0" * 64, "open_model_calls": 0},
    }
    write_json_file_atomic(paths.state, {
        "standalone_stop": fact, "started_at": fact["started_at"], "status": fact["status"],
        "termination_kind": fact["termination_kind"], "process_identity": identity,
        "pid": identity["pid"], "worker_count": 0, "exit_code": 0,
    })


def _turn_lock(paths, request_id):
    digest = hashlib.sha256(request_id.encode()).hexdigest()
    return paths.root / "turn_transitions" / f"{digest}.transition.lock"


def _old_birth(exit_now):
    process = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE, text=True)
    identity = build_process_identity(process.pid)
    if exit_now:
        process.communicate(input="done\n", timeout=15)
        assert process.returncode == 0
    return process, identity


def test_missing_and_live_old_generation_never_grant_drain(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    with standalone_lifecycle_guard(paths.root) as held:
        with gateway_lock_retirement_scope(paths, held) as drained:
            assert drained is False
        process, identity = _old_birth(False)
        try:
            _write_stop_fact(paths, identity=identity)
            with gateway_lock_retirement_scope(paths, held) as drained:
                assert drained is False
        finally:
            process.communicate(input="done\n", timeout=15)


@pytest.mark.skipif(os.name == "nt", reason="目录 FD 上原地删除需原生 POSIX")
def test_retired_turn_never_recreates_per_request_inode_and_keeps_refs(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    _, identity = _old_birth(True)
    _write_stop_fact(paths, identity=identity)
    request_id = "old-terminal"
    sidecar = _turn_lock(paths, request_id)
    refs = paths.root / "input_receipts" / "by_turn" / hashlib.sha256(request_id.encode()).hexdigest()
    refs.mkdir(parents=True)
    ref = refs / "live.json"
    ref.write_bytes(b"{}")
    with standalone_lifecycle_guard(paths.root) as held, gateway_lock_retirement_scope(paths, held) as drained:
        assert drained and gateway_lock_writers_drained(paths)
        with gateway_turn_transition(paths, request_id):
            write_json_file_atomic(paths.terminal / f"{request_id}.json", {
                "id": request_id, "schema_version": "gateway_terminal_request.v1",
                "status": "done", "turn_phase": "closed",
            })
            original = sidecar.stat()
            assert not retire_gateway_turn_transition(paths, request_id)
        assert os.path.samestat(sidecar.stat(), original)
        with gateway_turn_transition(paths, request_id):
            ref.unlink()
            assert retire_gateway_turn_transition(paths, request_id)
            assert os.path.samestat(sidecar.stat(), original)
        assert not sidecar.exists()
        for _ in range(20):
            with try_gateway_turn_transition(paths, request_id, create=False) as acquired:
                assert not acquired
            with gateway_turn_transition(paths, request_id):
                assert not sidecar.exists()
        assert len(list((paths.root / "terminal_replays").glob("*.lock"))) == 1
    assert not gateway_lock_writers_drained(paths)


@pytest.mark.skipif(os.name == "nt", reason="原生归档发布和目录锁清退需要 POSIX")
def test_archived_locks_resume_by_canonical_index_key_without_creating_missing(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    _, identity = _old_birth(True)
    _write_stop_fact(paths, identity=identity)
    paths.root.joinpath("archive").mkdir()
    requests = ("aged-a", "aged-b", "legacy-c", "young-d")
    with gateway_turn_transition(paths, requests[0]), gateway_turn_transition(paths, requests[3]):
        pass
    paths.done.mkdir(parents=True)
    chunks = {request_id: paths.done / f"{request_id}.chunks.jsonl" for request_id in requests}
    chunk_bytes = b'{"kind":"progress"}\n'
    for chunk in chunks.values():
        chunk.write_bytes(chunk_bytes)
    refs = paths.root / "input_receipts" / "by_turn" / hashlib.sha256(requests[0].encode()).hexdigest()
    refs.mkdir(parents=True)
    ref = refs / "live.json"
    ref.write_bytes(b"{}")
    bundles = []
    for request_id, chunk in chunks.items():
        row = {
            "id": request_id, "schema_version": "gateway_terminal_request.v1", "status": "done",
            "turn_phase": "closed", "completed_at": 99 if request_id.startswith("young-") else 1,
        }
        if not request_id.startswith("legacy-"):
            row["client_capabilities"] = {"chunk_replay_protocol": "sealed_v1"}
        bundles.append((request_id, [
            (f"requests/terminal/{request_id}.json", json.dumps(row).encode()),
            (chunk.relative_to(paths.root).as_posix(), chunk_bytes),
        ]))
    _publish_receipt_segment(paths, bundles)
    cursor = ""
    with standalone_lifecycle_guard(paths.root) as held, gateway_lock_retirement_scope(paths, held) as drained:
        assert drained
        for _ in requests:
            report = retire_archived_gateway_turn_locks_slice(
                paths, before=50, max_entries=1, max_ms=1000, resume_after=cursor,
            )
            assert not report["errors"] and report["scanned_entries"] == 1
            cursor = report["resume_after"]
        assert report["complete"] and not cursor
        assert _turn_lock(paths, "aged-a").is_file()
        assert chunks["aged-a"].is_file()
        assert not _turn_lock(paths, "aged-b").exists()
        assert not chunks["aged-b"].exists()
        assert chunks["legacy-c"].is_file()
        assert _turn_lock(paths, "young-d").is_file() and chunks["young-d"].is_file()

        ref.unlink()
        report = retire_archived_gateway_turn_locks_slice(paths, before=50, max_entries=1, max_ms=1000)
        assert report["retired_locks"] == report["retired_chunks"] == 1 and not report["errors"]
        assert not _turn_lock(paths, "aged-a").exists() and not chunks["aged-a"].exists()
        for chunk in chunks.values():
            relative = chunk.relative_to(paths.root).as_posix()
            assert lookup_sealed_receipt(paths, relative, no_repair=True) == chunk_bytes


@pytest.mark.skipif(os.name == "nt", reason="物理退役通过原生目录 FD 授权")
def test_distinct_retired_turns_sharing_a_stripe_do_not_wait_on_themselves(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    _, identity = _old_birth(True)
    _write_stop_fact(paths, identity=identity)
    candidates = {}
    for number in range(257):
        request_id = f"retired-{number}"
        key = hashlib.sha256(request_id.encode()).hexdigest()[:2]
        previous = candidates.setdefault(key, request_id)
        if previous != request_id:
            first, second = previous, request_id
            break
    else:
        pytest.fail("两条退役请求必须在固定条带内相撞")
    for request_id in (first, second):
        write_json_file_atomic(paths.terminal / f"{request_id}.json", {
            "id": request_id, "schema_version": "gateway_terminal_request.v1",
            "status": "done", "turn_phase": "closed",
        })

    with standalone_lifecycle_guard(paths.root) as held, gateway_lock_retirement_scope(paths, held) as drained:
        assert drained
        with gateway_turn_transition(paths, first), gateway_turn_transition(paths, second):
            assert not _turn_lock(paths, first).exists() and not _turn_lock(paths, second).exists()
            with try_gateway_turn_transition(paths, first) as acquired:
                assert not acquired
            attempts = []

            def probe_from_copied_context():
                with try_gateway_turn_transition(paths, second) as acquired:
                    attempts.append(acquired)

            context = copy_context()
            worker = threading.Thread(target=lambda: context.run(probe_from_copied_context), daemon=True)
            worker.start()
            worker.join(10)
            assert attempts == [False] and not worker.is_alive()
        assert len(list((paths.root / "terminal_replays").glob("*.lock"))) == 1


@pytest.mark.skipif(os.name == "nt", reason="物理退役通过原生目录 FD 授权")
def test_nested_turn_never_waits_for_another_threads_terminal_replay(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    _, identity = _old_birth(True)
    _write_stop_fact(paths, identity=identity)
    write_json_file_atomic(paths.terminal / "retired.json", {
        "id": "retired", "schema_version": "gateway_terminal_request.v1",
        "status": "done", "turn_phase": "closed",
    })
    entered, release = threading.Event(), threading.Event()

    def hold_retired():
        with gateway_turn_transition(paths, "retired"):
            entered.set()
            release.wait(30)

    with standalone_lifecycle_guard(paths.root) as held, gateway_lock_retirement_scope(paths, held) as drained:
        assert drained
        worker = threading.Thread(target=hold_retired, daemon=True)
        worker.start()
        try:
            assert entered.wait(10)
            with gateway_turn_transition(paths, "active"):
                with pytest.raises(BlockingIOError, match="gateway_terminal_replay_busy"), gateway_turn_transition(paths, "retired"):
                    pytest.fail("嵌套请求不应在原活动锁内等待其他线程的重放锁")
        finally:
            release.set()
            worker.join(10)
        assert not worker.is_alive()


@pytest.mark.parametrize(("case", "expected", "reason"), [
    ("prepared", "ACTIVE_TURN_OUTCOME_UNCERTAIN", "previous_gateway_exit"),
    ("timeout", "PROVIDER_TIMEOUT", "provider_wall_deadline"),
    ("stop", "INTERRUPTED", "gateway_shutdown"),
    ("cancel", "INTERRUPTED", "request_cancelled"),
    ("legacy-stop", "INTERRUPTED", "previous_gateway_exit"),
    ("live", None, None),
    ("unknown", None, None),
    ("invalid", None, None),
    ("pending_with_marker", None, None),
    ("pending_after_lease_clear", None, None),
])
def test_model_wait_recovery_never_requeues_the_original_call(tmp_path, case, expected, reason):
    from agent_py_agent.agent.gateway_parts.request_continuation import _record_model_wait

    paths = gateway_paths_from_root(tmp_path / "gateway")
    paths.processing.mkdir(parents=True)
    request_id, request_path, _response = submit_gateway_ask(paths, params=GatewayAskParams(prompt="恢复模型等待"))
    claim = claim_request(paths, request_path)
    assert claim is not None
    phase = "stop" if case in {"cancel", "legacy-stop"} else case if expected else "prepared"
    assert _record_model_wait(claim, "original-model-call", phase) == "recorded"

    written = read_json_snapshot(claim.path).payload
    if case == "live":
        identity = build_process_identity()
    elif case == "unknown":
        identity = None
    else:
        _, identity = _old_birth(True)
    if case == "cancel":
        written["cancel_requested"] = True
    elif case in {"stop", "timeout"}:
        written["model_wait_closeout"]["reason"] = reason
    elif case == "legacy-stop":
        written["model_wait_closeout"].pop("reason", None)
    written["lease_process_identity"] = identity
    written["lease_heartbeat_at"] = 1
    if case == "invalid":
        written["model_wait_closeout"]["execution_attempt_id"] = "different"
    if case.startswith("pending_"):
        written["status"] = "pending"
    if case == "pending_after_lease_clear":
        _clear_processing_lease(written)
    write_json_file_atomic(claim.path, written)

    report = recover_gateway_processing_requests(paths, startup=True)
    terminal = paths.terminal / claim.path.name
    if case == "pending_after_lease_clear":
        assert report["requeued"] == 1 and report["failed"] == 0
        assert request_path.is_file() and not claim.path.exists() and not terminal.exists()
        assert "model_wait_closeout" not in read_json_snapshot(request_path).payload
        return
    assert report["requeued"] == 0 and not request_path.exists()
    if expected is None:
        assert report["failed"] == 0 and claim.path.is_file() and not terminal.exists()
    else:
        assert report["failed"] == 1 and not claim.path.exists()
        isolated = read_json_snapshot(terminal).payload
        assert isolated["turn_phase"] == "closed"
        assert isolated["terminal_response"]["error_code"] == expected
        assert isolated["terminal_response"]["side_effect_state"] == "unknown"
        assert isolated["terminal_response"]["interruption_reason"] == reason
