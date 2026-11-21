"""60-TUI 1.4 回归：终态提交时删掉回合转换锁（持锁、身份协议），封存/退役时立刻回收旁车锁。

现场：每个请求留下一个 turn_transitions/<digest>.transition.lock，另有约 9.3k 个孤儿旁车锁；24h 宽限内只增不减。
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from agent_py_agent.agent.gateway_parts import recovery
from agent_py_agent.agent.gateway_parts.io import (
    _cleanup_orphan_lock_at,
    gateway_turn_transition,
    retire_gateway_turn_transition,
    try_gateway_turn_transition,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import claim_request
from agent_py_agent.agent.gateway_parts.request_client import GatewayAskParams, submit_gateway_ask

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


def test_terminal_commit_unlinks_turn_transition_lock_on_exit(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    recovery._ensure_recovery_dirs(paths)
    request_id, claim, terminal = _failed_terminal(paths)
    lock = _transition_lock(paths, request_id)
    assert lock.is_file(), "认领经过回合转换锁，锁文件应已存在"
    with gateway_turn_transition(paths, request_id):
        canonical = recovery._commit_gateway_terminal_request(paths, claim.path, paths.failed, request_id, terminal)
        assert lock.is_file(), "持锁期间不能删"
    assert canonical.is_file() and not lock.exists()
    # 普通进出（无终态提交）保留锁文件；未持锁时退役标记被忽略。
    with gateway_turn_transition(paths, "plain-turn"):
        pass
    assert _transition_lock(paths, "plain-turn").is_file()
    assert retire_gateway_turn_transition(paths, "plain-turn") is False
    assert retire_gateway_turn_transition(paths, "") is False


def test_retire_under_try_lock_and_nested_holder(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    with try_gateway_turn_transition(paths, "t1") as acquired:
        assert acquired
        assert retire_gateway_turn_transition(paths, "t1") is True
    assert not _transition_lock(paths, "t1").exists()
    with gateway_turn_transition(paths, "t2"):
        retire_gateway_turn_transition(paths, "t2")
        with try_gateway_turn_transition(paths, "t2") as nested:
            assert not nested  # 同线程再试锁拿不到，也不能抢先删
        assert _transition_lock(paths, "t2").is_file()
    assert not _transition_lock(paths, "t2").exists()


_CHILD = r"""
import sys, time
from pathlib import Path
from agent_py_agent.agent.gateway_parts.io import gateway_turn_transition
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
paths = gateway_paths_from_root(Path(sys.argv[1]))
print("waiting", flush=True)
with gateway_turn_transition(paths, "shared"):
    entered = time.time()
    lock = Path(sys.argv[2])
    print(f"entered {entered:.6f} exists={lock.is_file()}", flush=True)
"""


def test_retired_lock_keeps_cross_process_mutual_exclusion(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    lock = _transition_lock(paths, "shared")
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2])}
    with gateway_turn_transition(paths, "shared"):
        child = subprocess.Popen([sys.executable, "-c", _CHILD, str(paths.root), str(lock)], env=env,
                                 stdout=subprocess.PIPE, text=True)
        assert child.stdout.readline().strip() == "waiting"
        time.sleep(0.5)  # 子进程此时已打开旧 inode 并阻塞在 flock 上
        retire_gateway_turn_transition(paths, "shared")
        released = time.time()
    out, _ = child.communicate(timeout=30)
    assert child.returncode == 0, out
    entered = float(out.split()[1])
    assert entered >= released, "子进程不能在父进程临界区结束前进入"
    assert "exists=True" in out, "迟到者按身份协议重开后持有的是当前路径上的锁"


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
