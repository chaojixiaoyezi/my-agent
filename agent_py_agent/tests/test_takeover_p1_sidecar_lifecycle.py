"""同一启动锁内的旧代排空证明、清退和迟到回放。"""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agent_py_agent.agent.gateway_parts.io import (
    gateway_lock_retirement_scope,
    gateway_lock_writers_drained,
    gateway_turn_transition,
    retire_gateway_turn_transition,
    try_gateway_turn_transition,
    write_json_file_atomic,
)
from agent_py_agent.agent.gateway_parts.owner_retention import (
    _publish_receipt_segment,
    retire_archived_gateway_turn_locks_slice,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.standalone_lifecycle import standalone_lifecycle_guard
from agent_py_agent.agent.gateway_parts.standalone_stop import STANDALONE_STOP_SCHEMA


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
    command = [
        sys.executable, "-c",
        "import json; from agent_py_agent.agent.gateway_parts.daemon_metadata import build_process_identity; "
        "print(json.dumps(build_process_identity()), flush=True); input()",
    ]
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2])}
    process = subprocess.Popen(command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    identity = json.loads(process.stdout.readline())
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
    requests = ("aged-a", "aged-b", "young-c")
    with gateway_turn_transition(paths, requests[0]), gateway_turn_transition(paths, requests[2]):
        pass
    _publish_receipt_segment(paths, [
        (request_id, [(f"requests/terminal/{request_id}.json", json.dumps({
            "id": request_id, "schema_version": "gateway_terminal_request.v1", "status": "done",
            "turn_phase": "closed", "completed_at": 99 if request_id.startswith("young-") else 1,
        }).encode())])
        for request_id in requests
    ])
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
        assert not _turn_lock(paths, "aged-a").exists()
        assert not _turn_lock(paths, "aged-b").exists()
        assert _turn_lock(paths, "young-c").is_file()
