"""计划交接超时后，旧 Gateway 仍持有 HTTP 和插件的关闭责任。"""
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import decision_policy
from agent_py_agent.agent.gateway_parts import restart_service
from agent_py_agent.agent.gateway_parts.daemon_control import (
    build_process_identity,
    get_running_pid,
    write_pid_record,
)
from agent_py_agent.agent.gateway_parts.http_service import GatewayHTTPServer
from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.cli import gateway_process as process
from agent_py_agent.cli import gateway_restart_handover as handover
from agent_py_agent.cli.models import GatewayRunCleanupRequest, GatewayRunContext


@pytest.fixture
def context(tmp_path, monkeypatch):
    restart_service.reset_restart_drain_state()
    monkeypatch.setattr(decision_policy, "_HOST_SHUTDOWN", False)
    paths = gateway_paths_from_root(tmp_path / "gateway")
    paths.root.mkdir()
    config = SimpleNamespace(gateway_restart_handover_timeout_seconds=1.5,
                             gateway_restart_turn_wait_seconds=1, gateway_restart_drain_timeout_seconds=1,
                             gateway_restart_force_on_drain_timeout=True)
    agent = SimpleNamespace(config=config, root=tmp_path, home_paths=SimpleNamespace(root=tmp_path))
    yield GatewayRunContext(agent, paths, tmp_path / "agent.yaml", process_identity=build_process_identity(),
                            process_started_at=time.time())
    restart_service.reset_restart_drain_state()


def test_offline_update_reports_blocked_plugin_before_releasing_predecessor(context, monkeypatch, capsys):
    paths = context.paths
    pid = os.getpid()
    stop = process._GatewayHostStop()
    ready, entered, release, signals_restored = (threading.Event() for _ in range(4))
    http = GatewayHTTPServer(0, paths)

    def close_plugin():
        entered.set()
        assert release.wait(10.0)

    http.plugin_channel_pool = SimpleNamespace(close=close_plugin)

    def setup(*_args, **_kwargs):
        write_pid_record(paths.pid, process_identity=context.process_identity, started_at=context.process_started_at)
        write_json_file_atomic(paths.state, {"pid": pid, "process_identity": context.process_identity,
                                            "started_at": context.process_started_at})
        ready.set()
        return 0, pid

    def service_loop(*_args, **_kwargs):
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if report := handover.drain_for_requested_restart(context, context.process_identity):
                return report
            time.sleep(.01)
        pytest.fail("更新请求未到达原 Gateway")

    monkeypatch.setattr(process, "make_agent", lambda _args: context.agent)
    monkeypatch.setattr(process, "gateway_paths", lambda _agent: paths)
    monkeypatch.setattr(process, "_gateway_run_context_from_args", lambda _args: context)
    monkeypatch.setitem(context.__dict__, "older_data", SimpleNamespace(before_opening=lambda _checkpoint: None))
    monkeypatch.setattr(process, "_preflight_required_local_credential", lambda _agent: None)
    monkeypatch.setattr(process, "_cmd_gateway_run_setup", setup)
    monkeypatch.setattr(process, "_cmd_gateway_run_threads", lambda *_a, **_k: (
        stop, threading.Thread(), threading.Thread(), threading.Thread(), http,
    ))
    monkeypatch.setattr(process, "_install_gateway_signal_handlers", lambda *_a: {})
    monkeypatch.setattr(process, "_restore_gateway_signal_handlers", lambda *_a: signals_restored.set())
    monkeypatch.setattr(process, "_write_gateway_heartbeat", lambda *_a, **_k: None)
    monkeypatch.setattr(process, "_run_gateway_service_loop", service_loop)
    monkeypatch.setattr(process, "hand_over_to_successor", lambda *_a, **_k: pytest.fail("不应接班"))

    with ThreadPoolExecutor(max_workers=1) as executor:
        runner = executor.submit(process._run_standalone_gateway, SimpleNamespace(config=context.config_path), object())
        try:
            assert ready.wait(5.0), "旧 Gateway 未发布可供更新器核验的进程身份"
            assert handover.safe_stop_for_update(context.agent, paths, pid) == 2
            assert entered.is_set() and not runner.done() and not signals_restored.is_set()
            assert get_running_pid(paths.pid) == pid
            assert stop.pending_http_stop.is_alive() and not stop.pending_http_stop.daemon
            marker = read_json_file(restart_service.restart_completed_path(paths))
            state = read_json_file(paths.state)
            assert state["restart_drain"]["request_id"] == marker["request_id"]
            assert state["restart_drain"]["phase"] == "cleanup_failed"
            assert marker["old_process_identity"] == context.process_identity
            assert marker["cleanup_result"]["handover_allowed"] is False
            [ref] = marker["unresolved_operation_refs"]
            assert ref["reason"] == "http_shutdown_deadline_exceeded"
            assert ref["ref"] == "gateway_http_server.stop" and ref["side_effect_state"] == "unknown"
            assert "未结清 1 项（http_shutdown_deadline_exceeded）" in capsys.readouterr().err
        finally:
            release.set()
        assert runner.result(timeout=5.0) == 2
    assert signals_restored.is_set() and not paths.pid.exists()
    assert read_json_file(restart_service.restart_completed_path(paths)) == marker


def test_http_shutdown_may_exceed_local_join_cap_within_handover_budget(context, monkeypatch):
    stop = process._GatewayHostStop()
    local_join_cap = .025
    monkeypatch.setattr(process, "_NONBLOCKING_DRAIN_SECONDS", local_join_cap)
    timeouts = []

    def stop_http(*, timeout):
        timeouts.append(timeout)
        time.sleep(local_join_cap * 3)

    request = GatewayRunCleanupRequest(
        context, os.getpid(), stop, threading.Thread(), threading.Thread(), threading.Thread(),
        SimpleNamespace(stop=stop_http),
    )
    context.background_shutdown.pause_for_restart(deadline=time.monotonic() + 4.0)
    try:
        assert process._stop_http_for_handover(request, stop) is None
        assert stop.pending_http_stop is None
    finally:
        if stop.pending_http_stop is not None:
            stop.pending_http_stop.join(5.0)
    assert timeouts == [local_join_cap]


def test_http_shutdown_uses_already_consumed_absolute_deadline(context):
    stop = process._GatewayHostStop()
    stop.planned_handover = True
    timeouts = []
    request = GatewayRunCleanupRequest(
        context, os.getpid(), stop, threading.Thread(), threading.Thread(), threading.Thread(),
        SimpleNamespace(stop=lambda *, timeout: timeouts.append(timeout)),
    )
    context.background_shutdown.pause_for_restart(deadline=time.monotonic() - 1.0)
    try:
        report = process._cmd_gateway_run_cleanup(request)
        assert report["cleanup_error"] == "http_shutdown_deadline_exceeded"
        assert report["drain_complete"] is False
    finally:
        if stop.pending_http_stop is not None:
            stop.pending_http_stop.join(5.0)
    assert timeouts == [0.0]
