"""只推进时钟，不让假监护者发出任何真实信号。"""
from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import daemon_control as dc
from agent_py_agent.agent.gateway_parts import supervisor as sv
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root


class Clock:
    seconds = 0.

    def monotonic(self):
        return self.seconds

    def time(self):
        return 2000. + self.seconds

    def sleep(self, seconds):
        self.seconds += seconds
        assert self.seconds < 700, "冻结心跳反复延长了等待"


@pytest.fixture
def job(tmp_path, monkeypatch):
    clock = Clock()
    paths = gateway_paths_from_root(tmp_path)
    identity = dc.build_process_identity()
    pid = os.getpid()
    registration = dc.starting_pid_record(identity, clock.time())
    paths.pid.write_text(json.dumps(registration))
    agent = SimpleNamespace(config=SimpleNamespace(config_path="boot.yaml"))
    monitor = sv.GatewaySupervisor("boot.yaml", agent=agent)
    monitor._paths = paths
    stops, births = [], [pid]
    state = SimpleNamespace(paths=paths, clock=clock, monitor=monitor, stops=stops, births=births,
                            alive=True, identity=identity, pid=pid)
    pulse = dict(pid=pid, status="starting", process_identity=identity, started_at=clock.time(),
                 cpu_seconds=1., read_blocks=2, starting_step="初始化助手")
    paths.state.write_text(json.dumps(pulse))

    def progress(**values):
        pulse.update(**values)
        pulse.update(updated_at=clock.time(), starting_note=f"第 {clock.seconds} 轮")
        paths.heartbeat.write_text(json.dumps(pulse))

    def opened():
        dc.finish_gateway_start(paths.pid, registration, ready=True)
        progress(status="running", dispatcher_alive=True, dispatcher_state="running")
        paths.state.write_text(json.dumps(pulse))

    progress()
    state.progress, state.opened = progress, opened
    monkeypatch.setattr(sv, "time", clock)
    monkeypatch.setattr(sv, "_observe_supervisor_failure", lambda *a: None)
    monkeypatch.setattr(sv, "_record_supervisor_fault", lambda *a, **k: None)
    monkeypatch.setattr(sv, "get_running_pid_report",
                        lambda *a, **k: dc.RunningPidReport(pid if state.alive else None))
    monkeypatch.setattr(sv, "process_identity_is_live", lambda who: state.alive and who == identity)
    monkeypatch.setattr(monitor, "_check_adapter_health", lambda: True)
    monkeypatch.setattr(monitor, "_stop_gateway", lambda **kw: stops.append((clock.seconds, kw)) or True)
    monkeypatch.setattr(monitor, "_start_gateway", lambda: births.append(pid + 1) or pid + 1)
    for name in ("_log_error", "_log_warn", "_log_info"):
        monkeypatch.setattr(monitor, name, lambda text: None)
    return state


@pytest.mark.parametrize("field", ["starting_step", "cpu_seconds", "read_blocks"])
def test_hand_start_keeps_moving_for_ten_minutes(job, field):
    for instant in range(0, 601, 10):
        job.clock.seconds = instant
        job.progress(**{field: f"步骤{instant}" if field == "starting_step" else instant})
        assert sv._run_health_check(job.monitor, 2) == 0
    job.opened()
    assert sv._run_health_check(job.monitor, 2) == 0
    assert job.births == [job.pid] and not job.stops
    assert not sv.restart_gateway(job.monitor)
    assert job.births == [job.pid] and not job.stops


@pytest.mark.parametrize("moving", [True, False])
def test_child_wait_uses_last_change_not_pulse_time(job, moving, monkeypatch):
    def tick(seconds):
        job.clock.seconds += 10
        assert job.clock.seconds <= 620
        if job.clock.seconds == 600:
            job.opened()
        else:
            job.progress(read_blocks=int(job.clock.seconds) if moving else 2)

    monkeypatch.setattr(job.clock, "sleep", tick)
    child = SimpleNamespace(pid=job.pid, poll=lambda: None)
    result = sv._wait_for_gateway_start(job.monitor, child)
    assert result == (job.pid if moving else None)
    assert job.clock.seconds == (600 if moving else 120)
    if not moving:
        sv._run_health_check(job.monitor, 0)
        assert len(job.births) == 2 and len(job.stops) == 1 and job.stops[0][0] == 120
    else:
        assert len(job.births) == 1 and not job.stops
        # 上一轮检查安排的重启迟到，也不能打断刚开门的网关。
        assert not sv.restart_gateway(job.monitor)
        assert len(job.births) == 1 and not job.stops


def test_frozen_manual_start_expires_120_after_last_work(job):
    for instant in (0, 90, 150, 200, 209, 210):
        job.clock.seconds = instant
        job.progress(cpu_seconds=2 if instant >= 90 else 1)
        sv._run_health_check(job.monitor, 0)
    assert len(job.births) == 2
    assert job.stops == [(210, {"expected_identity": job.identity, "missing_pid": False})]


def test_dead_child_cannot_extend_its_wait(job):
    assert sv._run_health_check(job.monitor, 0) == 0
    job.alive = False
    job.clock.seconds = 10
    job.progress(cpu_seconds=999)
    sv._run_health_check(job.monitor, 2)
    assert len(job.births) == 2
    assert job.stops[0][1]["expected_identity"] == job.identity


def test_manual_restart_between_supervisor_lookup_and_spawn_wins_once(job, monkeypatch):
    job.paths.pid.unlink()
    job.alive = False
    job.births.clear()

    def manual(paths):
        with dc.gateway_start_slot(paths.pid) as inspect:
            previous, publish = inspect()
            assert not previous
            job.births.append(job.pid)
            publish(dc.gateway_seed_record(job.identity, ["gateway", "run"], job.clock.time()))
            job.alive = True

    def second(*args):
        job.births.append(job.pid + 1)
        return SimpleNamespace(pid=job.pid + 1, poll=lambda: 1)

    monkeypatch.setattr(sv, "_require_start_configuration", lambda sup: None)
    monkeypatch.setattr(sv, "check_standalone_sources", manual)
    monkeypatch.setattr(sv, "_spawn_gateway_process", second)
    sv.start_gateway(job.monitor)
    assert job.births == [job.pid] and not job.stops
    assert dc.read_pid_record(job.paths.pid)["pid"] == job.pid


def test_starting_timeout_cannot_stop_a_just_ready_process(job):
    assert sv._run_health_check(job.monitor, 0) == 0
    job.clock.seconds = 120
    job.opened()
    assert not sv.restart_gateway(job.monitor)
    assert not job.stops and not job.paths.stop_request.exists()


def test_stop_request_rechecks_starting_under_pid_lock(job):
    assert sv._run_health_check(job.monitor, 0) == 0
    job.clock.seconds = 120
    assert not job.monitor.gateway_is_still_starting()
    job.opened()
    assert sv._write_supervisor_stop_request(job.monitor, job.pid, job.identity) is None
    assert not job.paths.stop_request.exists()


def test_dead_start_that_withdrew_both_files_is_replaced(job, monkeypatch):
    assert sv._run_health_check(job.monitor, 0) == 0
    job.paths.pid.unlink()
    job.paths.state.unlink()
    job.alive = False
    job.monitor._agent.config.gateway_stop_timeout = 1
    monkeypatch.delattr(job.monitor, "_stop_gateway")
    monkeypatch.setattr(sv, "terminate_pid", lambda pid: pytest.fail("不向已退进程发信号"))
    assert sv._run_health_check(job.monitor, 2) == 0
    assert len(job.births) == 2


@pytest.mark.parametrize("damaged", ["heartbeat", "state"])
def test_one_damaged_report_does_not_shorten_the_start_window(job, damaged):
    assert sv._run_health_check(job.monitor, 0) == 0
    failures = 0
    for instant in range(10, 110, 10):
        job.clock.seconds = instant
        job.progress(read_blocks=instant)
        getattr(job.paths, damaged).write_text("{")
        failures = sv._run_health_check(job.monitor, failures)
        assert job.monitor._last_health_load_errors
    assert not job.stops and job.births == [job.pid]
    job.clock.seconds = 120 if damaged == "heartbeat" else 220
    job.progress(read_blocks=100)
    getattr(job.paths, damaged).write_text("{")
    assert not job.monitor._is_gateway_healthy()
    assert not job.monitor.gateway_is_still_starting()
    job.opened()
    assert sv._run_health_check(job.monitor, failures) == 0
    assert not job.stops and job.births == [job.pid]
