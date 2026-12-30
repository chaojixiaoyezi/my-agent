"""各入口共用本代工作量和单调时钟。测试不派生网关，也不向进程发信号。"""
from __future__ import annotations

import json
import os
import threading
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import daemon_control as dc
from agent_py_agent.agent.gateway_parts import status_rendering as status
from agent_py_agent.agent.gateway_parts import supervisor as sv
from agent_py_agent.cli import gateway_process as host
from agent_py_agent.cli import gateway_restart_handover as handover
from agent_py_agent.cli import gateway_start_command as start
from agent_py_agent.cli import supervisor as start_all
from agent_py_agent.cli.chat_parts import tui_preflight
from agent_py_agent.tests.test_m1_stop_during_startup import boot as boot


@pytest.fixture
def slow(boot, monkeypatch):
    paths, pid = boot.paths, os.getpid()
    paths.root.mkdir(exist_ok=True)
    anchor = time.time()
    clock = SimpleNamespace(now=0., moving=True, opens=600, births=0, drain=False, exact=False)
    clock.monotonic = lambda: clock.now
    clock.time = lambda: anchor + clock.now
    registration = dc.starting_pid_record(boot.identity, anchor)

    def publish():
        started = clock.now < clock.opens
        facts = dict(pid=pid, status="starting" if started else "running", process_identity=boot.identity,
                     started_at=anchor, updated_at=clock.time(), starting_step="恢复未完成请求",
                     cpu_seconds=1, read_blocks=int(clock.now) if clock.moving else 0,
                     dispatcher_alive=not started, dispatcher_state="running" if not started else "starting")
        if clock.drain:
            facts["restart_request_id"] = "test-restart"
        if not started:
            dc.write_pid_record(paths.pid, process_identity=boot.identity, started_at=anchor)
        paths.heartbeat.write_text(json.dumps(facts))
        if not started or not paths.state.exists():
            paths.state.write_text(json.dumps(facts))

    def manual():
        paths.pid.write_text(json.dumps(registration))
        publish()

    def advance(interval):
        clock.now += interval if clock.exact else 10
        assert clock.now <= 610
        publish()

    def spawn(*args, **kwargs):
        clock.births += 1
        publish()
        return SimpleNamespace(pid=pid, poll=lambda: None)

    def unexpected(*args, **kwargs):
        pytest.fail("不应重复停止已启动的网关")

    clock.sleep, clock.manual = advance, manual
    for module in (start, status, handover, start_all, sv, tui_preflight):
        monkeypatch.setattr(module, "time", clock)
    for module in (start, host):
        monkeypatch.setattr(module, "_spawn_gateway_process", spawn)
        monkeypatch.setattr(module, "_write_gateway_stop_request", unexpected)
        monkeypatch.setattr(module, "terminate_pid", unexpected)
    monkeypatch.setattr(host, "cmd_gateway_stop", lambda args: 0)
    return clock


@pytest.mark.parametrize("command", ["start", "restart"])
def test_start_and_restart_keep_their_only_child(boot, slow, command, capsys):
    assert boot.invoke(command) == 0
    assert (slow.births, slow.now) == (1, 600)
    report = capsys.readouterr()
    assert "网关正在启动：恢复未完成请求，已 0 秒" in report.out + report.err


@pytest.mark.parametrize("command,option", [("start", "--timeout"), ("start", "--ready-timeout"), ("restart", "--timeout")])
def test_explicit_limit_leaves_the_start_running(boot, slow, command, option, capsys):
    slow.exact = True
    assert boot.invoke(command, option, "7") == 2
    assert slow.now == pytest.approx(7)
    assert slow.births == 1 and boot.paths.pid.exists() and not boot.paths.stop_request.exists()
    report = capsys.readouterr()
    assert "GATEWAY_START_TIMEOUT" in report.err
    assert "仍在启动" in report.err and "无需再次启动" in report.err


def test_restart_joins_a_supervisor_winner(boot, slow, monkeypatch):
    def race(args):
        slow.manual()
        return 0

    monkeypatch.setattr(host, "cmd_gateway_stop", race)
    assert boot.invoke("restart") == 0
    assert not slow.births and slow.now == 600


def test_restart_does_not_stop_a_supervisor_winner_that_is_already_ready(boot, slow, monkeypatch):
    def race(args):
        slow.opens = 0
        slow.manual()
        return 0

    monkeypatch.setattr(host, "cmd_gateway_stop", race)
    assert boot.invoke("restart") == 0
    assert not slow.births


@pytest.mark.parametrize("moving", [True, False])
def test_terminal_wait(boot, slow, moving):
    slow.moving = moving
    slow.manual()
    notices = []
    view = SimpleNamespace(application=SimpleNamespace(loop=None), stop_event=threading.Event(),
                           runtime=SimpleNamespace(set_notice=lambda text, **_: notices.append(text)))
    outcome = tui_preflight.wait_for_gateway_readiness(
        boot.paths, timeout=3, on_observation=tui_preflight._gateway_starting_observer(view))
    assert outcome.ready == moving
    assert slow.now == (600 if moving else 120)
    assert "网关正在启动：恢复未完成请求，已 10 秒" in notices


@pytest.mark.parametrize("entry", ["plain", "start-all", "drain"])
def test_other_waiters_follow_a_moving_start(boot, slow, entry, capsys):
    slow.drain = entry == "drain"
    slow.manual()
    if entry == "plain":
        assert status.wait_for_gateway_running(boot.paths, 3) == (os.getpid(), True)
    elif entry == "drain":
        assert handover._wait_for_cli_restart(boot.paths, 1, "test-restart", 30, separate_startup=True) == 0
    else:
        agent = SimpleNamespace(config=SimpleNamespace(config_path="boot.yaml"))
        assert start_all._wait_for_gateway_ready(boot.paths, agent) == (os.getpid(), True)
    assert slow.now == 600
    report = capsys.readouterr()
    assert "网关正在启动：恢复未完成请求" in report.out + report.err


@pytest.mark.parametrize("seconds", [10, 100])
def test_progress_reuses_the_readiness_heartbeat(boot, slow, monkeypatch, seconds):
    slow.exact, slow.opens = True, seconds
    reads, original = [], status.read_json_snapshot

    def count(path, **kwargs):
        if path == boot.paths.heartbeat:
            reads.append(slow.now)
        return original(path, **kwargs)

    monkeypatch.setattr(status, "read_json_snapshot", count)
    monkeypatch.setattr(start, "read_json_snapshot", count, raising=False)
    assert boot.invoke("start", "--ready-timeout", str(seconds + 2)) == 0
    print("心跳读取", seconds, len(reads), "轮询", len(set(reads)))
    assert len(reads) == len(set(reads)) >= seconds


@pytest.mark.parametrize("entry", ["child", "start-all"])
def test_ready_at_the_last_poll_is_observed(boot, slow, entry):
    agent = SimpleNamespace(config=SimpleNamespace(config_path="boot.yaml"))
    for ready in (True, False):
        slow.now, slow.moving, slow.opens = 0, False, 120 if ready else 130
        boot.paths.state.unlink(missing_ok=True)
        slow.manual()
        if entry == "child":
            sup = sv.GatewaySupervisor("boot.yaml", agent=agent)
            sup._paths = boot.paths
            child = SimpleNamespace(pid=os.getpid(), poll=lambda: None)
            assert sv._wait_for_gateway_start(sup, child) == (child.pid if ready else None)
        else:
            assert start_all._wait_for_gateway_ready(boot.paths, agent) == ((os.getpid(), True) if ready else None)
        assert slow.now == 120


def test_explicit_drain_budget_only_applies_to_the_new_process(boot, slow, capsys):
    slow.drain = slow.exact = True
    slow.manual()
    assert handover._wait_for_cli_restart(boot.paths, 1, "test-restart", 30, separate_startup=True, ready_timeout=7.) == 2
    assert slow.now == 7
    assert "网关仍在启动，无需再次启动" in capsys.readouterr().err


def test_changing_foreign_pulse_and_display_note_cannot_buy_time(boot, slow, monkeypatch):
    slow.manual()
    advance = slow.sleep

    def wrong_birth(seconds):
        advance(seconds)
        pulse = json.loads(boot.paths.heartbeat.read_bytes())
        pulse["process_identity"] = {**boot.identity, "start_time": "prior"}
        pulse["starting_note"] = "前任消息"
        boot.paths.heartbeat.write_text(json.dumps(pulse))

    seen = []
    monkeypatch.setattr(slow, "sleep", wrong_birth)
    outcome = tui_preflight.wait_for_gateway_readiness(boot.paths, timeout=3, on_observation=seen.append)
    assert not outcome.ready and outcome.reason == "GATEWAY_START_TIMEOUT"
    assert slow.now == 120
    assert all(item.starting["starting_note"] != "前任消息" for item in seen)


@pytest.mark.parametrize("phase", ["empty", "damaged", "old", "publishing"])
def test_join_waits_for_running_unless_stop_targets_the_birth(boot, slow, phase, capsys):
    slow.exact = True
    slow.manual()
    paths = boot.paths
    if phase == "publishing":
        dc.finish_gateway_start(paths.pid, dc.read_pid_record(paths.pid), ready=True)
    else:
        paths.stop_request.write_text({"empty": "{}", "damaged": "{", "old": '{"requested_at":1,"reason":"old"}'}[phase])
    assert not status.gateway_readiness(paths).ready
    assert boot.invoke("start", "--ready-timeout", "7") == 2
    assert slow.now == 7 and not slow.births and "GATEWAY_START_TIMEOUT" in capsys.readouterr().err
    slow.manual()
    dc.write_targeted_gateway_stop_request(paths.pid, paths.stop_request, reason="planned", expected_identity=boot.identity)
    assert boot.invoke("start", "--ready-timeout", "7") == 0
    assert slow.now == 7 and paths.stop_request.exists() and not slow.births


@pytest.mark.parametrize("seconds", [7, 70])
def test_timeout_is_not_reclassified_by_one_more_read(boot, slow, monkeypatch, seconds, capsys):
    slow.exact = True
    reads, read = [], status.read_json_snapshot

    def observe(path, **kwargs):
        report = read(path, **kwargs)
        if path == boot.paths.heartbeat:
            reads.append(slow.now)
            if slow.now == seconds:
                slow.opens = seconds
                slow.manual()
        return report

    monkeypatch.setattr(status, "read_json_snapshot", observe)
    monkeypatch.setattr(start, "read_json_snapshot", observe, raising=False)
    result = boot.invoke("start", "--ready-timeout", str(seconds))
    output = capsys.readouterr()
    print("时限", seconds, "读取", len(reads), "截止轮", reads.count(seconds), output.err.splitlines()[-1])
    assert result == 2 and "reason=GATEWAY_START_TIMEOUT" in output.err and "GATEWAY_READY" not in output.err
    assert reads.count(seconds) == 1


def test_join_preserves_the_exit_seen_on_the_second_poll(boot, slow, monkeypatch, capsys):
    slow.manual()

    def exit_during_wait(interval):
        slow.now += interval
        boot.paths.pid.unlink()

    monkeypatch.setattr(slow, "sleep", exit_during_wait)
    assert boot.invoke("start", "--ready-timeout", "7") == 2
    assert "GATEWAY_PROCESS_EXITED" in capsys.readouterr().err


@pytest.mark.parametrize("outer", [True, False])
def test_linked_runtime_root_still_checks_the_state_file_and_owner_boundary(boot, slow, tmp_path, outer):
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root

    slow.opens, slow.exact = 4, True
    moved = tmp_path / "moved"
    root = boot.paths.root
    root.rename(moved)
    root.symlink_to(moved, target_is_directory=True)
    slow.manual()
    if outer:
        old = tmp_path / "before"
        old.symlink_to(tmp_path, target_is_directory=True)
        alias = gateway_paths_from_root(old / "moved")
        assert not status.gateway_readiness(alias).load_errors
    assert boot.invoke("start", "--ready-timeout", "7") == 0
    assert slow.now == pytest.approx(4) and not slow.births
    assert status.gateway_readiness(boot.paths).ready
    for relative in ("owners/local/main", "owners/providers/feishu/users/ou_7"):
        owner = tmp_path / relative
        owner.mkdir(parents=True)
        (owner / "service").symlink_to(moved, target_is_directory=True)
        assert not status.gateway_readiness(gateway_paths_from_root(owner / "service")).ready
    for path in (boot.paths.state, boot.paths.heartbeat):
        target = tmp_path / path.name
        path.rename(target)
        path.symlink_to(target)
    assert not status.gateway_readiness(boot.paths).ready


@pytest.mark.parametrize("columns", [40, 80])
def test_long_owner_notes_only_repaint_one_terminal_row(monkeypatch, columns):
    import io
    import shutil

    from agent_py_agent.agent.common.display_width import display_width

    terminal = io.StringIO()
    terminal.isatty = lambda: True
    monkeypatch.setattr(status.sys, "stderr", terminal)
    monkeypatch.setattr(shutil, "get_terminal_size", lambda: os.terminal_size((columns, 24)))
    clock = SimpleNamespace(now=0)
    clock.monotonic = lambda: clock.now
    monkeypatch.setattr(status, "time", clock)
    progress = status.StartupProgress()
    for n in range(3):
        clock.now = n * 60
        progress.show({"starting_step": "接管旧数据",
                       "starting_note": f"正在把旧版留下的数据接进数据库：1000 个人里转完了 {n} 个，一共接好了 0 类"})
    progress.show({"starting_step": "工作" * 80})
    rows = terminal.getvalue().split("\n")
    assert rows[-1] == "" and len(rows) == 5
    for i, row in enumerate(rows[:-1]):
        if i:
            assert row.startswith("\033[1A\r\033[K")
            row = row.removeprefix("\033[1A\r\033[K")
        assert display_width(row) < columns
        if i < 3:
            assert row == f"网关正在启动：接管旧数据，已 {i * 60} 秒"
        assert row.endswith(" 秒")
