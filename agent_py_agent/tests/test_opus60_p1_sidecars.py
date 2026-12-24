"""验证混版保留原锁 inode、迟到续租无创建及孤儿旁车的保护条件。"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import threading
import time

import pytest

from agent_py_agent.agent.gateway_parts import recovery
from agent_py_agent.agent.gateway_parts.io import (
    _cleanup_orphan_lock_at,
    gateway_turn_transition,
    read_json_snapshot,
    try_gateway_turn_transition,
    write_json_file_atomic,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import claim_request
from agent_py_agent.agent.gateway_parts.request_client import GatewayAskParams, submit_gateway_ask
from agent_py_agent.agent.user_space import kept_files

fcntl = pytest.importorskip("fcntl")


def _transition_lock(paths, request_id):
    digest = hashlib.sha256(request_id.encode("utf-8")).hexdigest()
    return paths.root / "turn_transitions" / f"{digest}.transition.lock"


def _failed_terminal(paths):
    request_id, request_path, _ = submit_gateway_ask(paths, params=GatewayAskParams(prompt="锁回收回归", save=False))
    claim = claim_request(paths, request_path)
    assert claim is not None
    payload = recovery.read_json_file_report(claim.path).payload
    context = {"request_path": claim.path, "payload": payload, "agent": None, "status": "failed",
               "error_code": "GATEWAY_PROCESSING_TIMEOUT", "error": "合成失败",
               "event_type": "gateway_request_processing_failed"}
    response = recovery._build_gateway_failure_response(context)
    return request_id, claim, recovery._terminal_gateway_request_payload(request_id, payload, response)


def test_terminal_commit_preserves_old_lock_inode(tmp_path):
    with kept_files.writable_process_scope(False):
        paths = gateway_paths_from_root(tmp_path / "gateway")
        recovery._ensure_recovery_dirs(paths)
        request_id, claim, terminal = _failed_terminal(paths)
        with gateway_turn_transition(paths, request_id):
            pass
        lock = _transition_lock(paths, request_id)
        original = lock.stat()
        with gateway_turn_transition(paths, request_id):
            canonical = recovery._commit_gateway_terminal_request(paths, claim.path, paths.failed, request_id, terminal)
            assert os.path.samestat(lock.stat(), original)
        assert canonical.is_file()
        assert os.path.samestat(lock.stat(), original)


def test_existing_turn_probe_never_creates_lock(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    with try_gateway_turn_transition(paths, "missing", create=False) as acquired:
        assert not acquired
    assert not paths.root.exists()
    with gateway_turn_transition(paths, "held"):
        with try_gateway_turn_transition(paths, "held", create=False) as acquired:
            assert not acquired
    with try_gateway_turn_transition(paths, "held", create=False) as acquired:
        assert acquired
    lock = _transition_lock(paths, "held")
    lock.unlink()
    for _ in range(100):
        with try_gateway_turn_transition(paths, "held", create=False) as acquired:
            assert not acquired
    assert not lock.exists()


_CHILD = r"""
import fcntl, os, sys
with open(sys.argv[1], "ab+", buffering=0) as handle:
    print("opened", flush=True)
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    print(os.fstat(handle.fileno()).st_ino, flush=True)
"""


def test_legacy_waiter_keeps_cross_process_mutual_exclusion(tmp_path):
    with kept_files.writable_process_scope(False):
        paths = gateway_paths_from_root(tmp_path / "gateway")
        recovery._ensure_recovery_dirs(paths)
        request_id, claim, terminal = _failed_terminal(paths)
        with gateway_turn_transition(paths, request_id):
            pass
        lock = _transition_lock(paths, request_id)
        original = lock.stat()
        with gateway_turn_transition(paths, request_id):
            child = subprocess.Popen([sys.executable, "-c", _CHILD, str(lock)], stdout=subprocess.PIPE, text=True)
            try:
                assert child.stdout.readline().strip() == "opened"
                recovery._commit_gateway_terminal_request(paths, claim.path, paths.failed, request_id, terminal)
                assert os.path.samestat(lock.stat(), original)
                assert child.poll() is None
            except BaseException:
                child.kill()
                child.communicate(timeout=10)
                raise
        out, _ = child.communicate(timeout=10)
        assert child.returncode == 0
        assert int(out.strip()) == original.st_ino


def test_snapshot_uses_atomic_data_without_creating_a_lock_and_rejects_links(tmp_path):
    target = tmp_path / "receipt.json"
    write_json_file_atomic(target, {"status": "done"})
    lock = target.with_name("receipt.json.lock")
    lock.unlink(missing_ok=True)
    assert read_json_snapshot(target).payload == {"status": "done"}
    assert not lock.exists()
    symlink = tmp_path / "alias.json"
    symlink.symlink_to(target)
    assert read_json_snapshot(symlink).load_error
    os.link(target, tmp_path / "hard.json")
    assert read_json_snapshot(target).load_error


def test_young_orphan_sidecar_removed_without_grace_but_live_or_backed_locks_kept(tmp_path):
    folder = tmp_path / "terminal"
    folder.mkdir()
    descriptor = os.open(folder, os.O_RDONLY)
    try:
        (folder / "gone.json.lock").write_bytes(b"")
        assert _cleanup_orphan_lock_at(descriptor, "gone.json.lock", current=time.time()) is False  # 默认 24h 宽限
        assert _cleanup_orphan_lock_at(descriptor, "gone.json.lock", current=time.time(), min_age_seconds=0) is True
        assert not (folder / "gone.json.lock").exists()
        (folder / "live.json").write_text(json.dumps({"id": "live"}))
        (folder / "live.json.lock").write_bytes(b"")
        assert _cleanup_orphan_lock_at(descriptor, "live.json.lock", current=time.time(), min_age_seconds=0) is False
        (folder / "held.json.lock").write_bytes(b"")
        with open(folder / "held.json.lock", "ab+", buffering=0) as held:
            fcntl.flock(held.fileno(), fcntl.LOCK_EX)
            outcome = []
            worker = threading.Thread(target=lambda: outcome.append(
                _cleanup_orphan_lock_at(descriptor, "held.json.lock", current=time.time(), min_age_seconds=0)))
            worker.start()
            worker.join(5)
            assert outcome == [False] and (folder / "held.json.lock").exists()
    finally:
        os.close(descriptor)
