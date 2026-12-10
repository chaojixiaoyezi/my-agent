"""原交接标记的锁争用不能延长发布权限。"""

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.conversation.background_shutdown import BackgroundShutdown
from agent_py_agent.agent.gateway_parts import restart_service
from agent_py_agent.agent.gateway_parts.daemon_metadata import build_process_identity
from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.cli import gateway_restart_handover as handover


@pytest.fixture
def gateway(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    paths.root.mkdir()
    config = SimpleNamespace(gateway_restart_handover_timeout_seconds=1.5,
                             gateway_restart_turn_wait_seconds=0, gateway_restart_drain_timeout_seconds=1)
    identity = build_process_identity()
    if restart_service.complete_process_identity(identity) is None:
        pytest.skip("宿主未提供可核对的进程出生身份")
    context = SimpleNamespace(
        paths=paths, agent=SimpleNamespace(config=config), process_identity=identity,
        process_started_at=time.time(), background_shutdown=BackgroundShutdown(),
    )
    write_json_file_atomic(paths.state, {"status": "running", "pid": os.getpid(), "process_identity": identity,
                                        "started_at": context.process_started_at})
    try:
        yield context
    finally:
        restart_service.reset_restart_drain_state()


@contextmanager
def _hold_marker_lock(path):
    locked, release = threading.Event(), threading.Event()

    def lock_owner():
        with locked_json_path(path):
            locked.set()
            assert release.wait(10)

    with ThreadPoolExecutor(max_workers=1) as worker:
        future = worker.submit(lock_owner)
        try:
            assert locked.wait(5)
            yield
        finally:
            release.set()
        future.result(timeout=5)


def test_pending_marker_lock_timeout_keeps_predecessor_serving(gateway):
    paths = gateway.paths
    marker = restart_service.restart_completed_path(paths)
    request = restart_service.submit_restart_request(
        paths, target_pid=os.getpid(), requester={"kind": "cli"}, reason="停机前标记锁争用",
        cooldown_seconds=0, operation="stop_for_update", config=gateway.agent.config,
    )["request"]
    with _hold_marker_lock(marker):
        assert handover.drain_for_requested_restart(gateway, gateway.process_identity) is None
        state = read_json_file(paths.state)
        assert state["status"] == "running"
        assert state["restart_drain"]["request_id"] == request["request_id"]
        assert state["restart_drain"]["phase"] == "cancelled"
        assert state["restart_drain"]["reason"] == "restart_marker_unavailable"
        assert not state["restart_drain"]["service_cleanup_started"]
        assert not gateway.background_shutdown.restart_paused
        assert not restart_service.restart_draining()
    assert not marker.exists()
    assert restart_service.pending_restart_request(paths, pid=os.getpid()) is None


def test_final_marker_lock_cannot_grant_handoff_after_updater_timeout(gateway, caplog):
    paths = gateway.paths
    marker_path = restart_service.restart_completed_path(paths)

    def drain_and_finalize():
        waiting_until = time.monotonic() + 5
        while time.monotonic() < waiting_until:
            if restart_service.pending_restart_request(paths, pid=os.getpid()):
                break
            time.sleep(.01)
        else:
            pytest.fail("测试更新器未登记原进程请求")

        report = handover.drain_for_requested_restart(gateway, gateway.process_identity)
        assert report is not None
        marker = report["restart"]
        assert marker["cleanup_result"]["status"] == "pending"
        with _hold_marker_lock(marker_path):
            result = handover.finalize_restart_cleanup(
                gateway, marker, {"drain_complete": True}, proof_deadline=report["final_proof_deadline"],
                publish_deadline=report["restart_publish_deadline"],
            )
            assert time.monotonic() >= report["restart_publish_deadline"]
            assert result["status"] == "incomplete" and result["handover_allowed"] is False
            assert result["reason"] == "restart_marker_publish_deadline"
            phase = read_json_file(paths.state)["restart_drain"]
            assert phase["request_id"] == marker["request_id"]
            if phase["phase"] == "cleanup_failed":
                assert phase["reason"] == "restart_marker_publish_deadline"
            else:
                # 超时后的状态投影只尝试一次，可能与更新器的状态读取相撞。
                # 按格式化后的正文匹配：同进程先装上的脱敏 LogRecord 工厂会预先插值并清空 record.args。
                assert phase["phase"] == "tool_drain"
                assert any(
                    record.name == handover.__name__
                    and record.getMessage() == (
                        f"gateway_restart_cleanup_failure_write_deferred request_id={marker['request_id']!r:.96} "
                        f"record={paths.state.name} error=BlockingIOError"
                    )
                    for record in caplog.records
                )
        return marker

    with ThreadPoolExecutor(max_workers=1) as worker:
        predecessor = worker.submit(drain_and_finalize)
        assert handover.safe_stop_for_update(gateway.agent, paths, os.getpid()) == 2
        marker = predecessor.result(timeout=5)
    assert read_json_file(marker_path) == marker
    assert restart_service.consume_restart_marker(paths, old_pid_alive=lambda _pid: False) is None
