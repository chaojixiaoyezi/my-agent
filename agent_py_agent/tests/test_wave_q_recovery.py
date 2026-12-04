"""模型物理等待与未完成队列移动的进程退出恢复。"""

import subprocess
import sys
from pathlib import Path

import pytest

from agent_py_agent.agent.gateway_parts.io import read_json_snapshot
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.recovery import recover_gateway_processing_requests
from agent_py_agent.agent.gateway_parts.request_client import GatewayAskParams, submit_gateway_ask

_CRASHING_WORKER = """
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from agent_py_agent.agent.gateway_parts import recovery
from agent_py_agent.agent.gateway_parts.io import gateway_turn_transition, read_json_snapshot
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import claim_request
from agent_py_agent.agent.gateway_parts.request_binding import GatewayActiveTurnTransition
from agent_py_agent.agent.gateway_parts.request_continuation import _RequestContinuation

pending, case = Path(sys.argv[1]), sys.argv[2]
paths = gateway_paths_from_root(pending.parent.parent.parent)
claim = claim_request(paths, pending)
assert claim is not None

class ModelCall:
    model_call_id = "original-model-call"
    started = False
    done = False

    def start(self):
        self.started = True

    def exited(self):
        return self.done

    def try_result(self):
        return SimpleNamespace(exc=None, guard_outcome="") if self.done else None

parked = ModelCall()
continuation = _RequestContinuation(claim, None, parked=parked)
assert continuation.publish_prepared()
assert not continuation.probe()
assert parked.started
assert read_json_snapshot(claim.path).payload["model_wait_closeout"]["phase"] == "prepared"

if case == "finished":
    parked.done = True
    acquired, release = threading.Event(), threading.Event()

    def hold_turn():
        with gateway_turn_transition(paths, claim.request_id):
            acquired.set()
            assert release.wait(10)

    holder = threading.Thread(target=hold_turn)
    holder.start()
    try:
        assert acquired.wait(10)
        assert not continuation.probe()
        assert continuation.retry_at > 0
        assert read_json_snapshot(claim.path).payload["model_wait_closeout"]["phase"] == "prepared"
    finally:
        release.set()
        holder.join(10)
    assert not holder.is_alive()
    assert continuation.probe()
    assert "model_wait_closeout" not in read_json_snapshot(claim.path).payload

if case == "interrupted_move":
    def crash_before_rename(source, target, payload, **kwargs):
        assert source == claim.path
        assert target == pending
        assert payload["status"] == "pending"
        os._exit(42)

    recovery.move_pending_request = crash_before_rename
    transition = GatewayActiveTurnTransition(claim.path, claim.request_id, claim.execution_attempt_id)
    recovery.requeue_current_processing_request(paths, claim, transition, not_before_at=time.time() + 1)
    raise AssertionError("expected exit after the pending write")

os._exit(42)
"""


@pytest.fixture(params=["local/main", "feishu/user"], ids=["tui", "feishu"])
def queued_ask(tmp_path, request):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    paths.processing.mkdir(parents=True)
    channel = {"local/main": "chat", "feishu/user": "feishu"}[request.param]
    user = {"local/main": "local-agent", "feishu/user": "feishu-user"}[request.param]
    params = GatewayAskParams(
        prompt="验证崩溃恢复",
        chat_session_id="recovery-session",
        channel=channel,
        channel_user_id=user,
        canonical_user_id=user,
        tui_streaming=request.param == "local/main",
    )
    _, pending, _ = submit_gateway_ask(paths, params=params)
    return paths, pending, user


def _crash_worker(pending, case):
    worker = subprocess.run(
        [sys.executable, "-c", _CRASHING_WORKER, str(pending), case],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert worker.returncode == 42, worker.stderr


@pytest.mark.parametrize("case", ["in_progress", "finished"])
def test_crash_recovery_respects_physical_model_exit(queued_ask, case):
    paths, pending, user = queued_ask
    _crash_worker(pending, case)

    report = recover_gateway_processing_requests(paths, startup=True)
    processing = paths.processing / pending.name
    terminal = paths.terminal / pending.name
    assert not processing.exists()
    if case == "in_progress":
        assert report["failed"] == 1 and report["requeued"] == 0
        assert not pending.exists()
        response = read_json_snapshot(terminal).payload["terminal_response"]
        assert response["error_code"] == "ACTIVE_TURN_OUTCOME_UNCERTAIN"
        assert response["side_effect_state"] == "unknown"
    else:
        assert report["failed"] == 0 and report["requeued"] == 1
        assert not terminal.exists()
        row = read_json_snapshot(pending).payload
        assert row["user_id"] == user
        assert row["status"] == "pending"
        assert row["active_turn_recovery"]["unplanned_resume_count"] == 1
        assert "model_wait_closeout" not in row


def test_interrupted_requeue_finishes_once_on_startup(queued_ask):
    paths, pending, user = queued_ask
    _crash_worker(pending, "interrupted_move")
    processing = paths.processing / pending.name
    written = read_json_snapshot(processing).payload
    assert written["status"] == "pending"
    assert "model_wait_closeout" not in written
    assert "lease_owner" not in written
    assert not pending.exists()

    first = recover_gateway_processing_requests(paths, startup=True)
    assert first["failed"] == 0 and first["requeued"] == 1
    assert not processing.exists()
    durable = pending.read_bytes()
    assert read_json_snapshot(pending).payload["user_id"] == user

    second = recover_gateway_processing_requests(paths, startup=True)
    assert second["failed"] == 0 and second["requeued"] == 0
    assert pending.read_bytes() == durable
    assert not (paths.terminal / pending.name).exists()
