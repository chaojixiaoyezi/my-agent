"""整机扫描用临时进程目录、合成映像和固定时钟，不访问宿主进程。"""
from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import runtime_process_discovery as fence


def _stat(pid, state, ticks=100, name="python3"):
    return f"{pid} ({name}) {state} " + "0 " * 18 + f"{ticks} 0\n"


@pytest.fixture
def scan(tmp_path, monkeypatch):
    proc = tmp_path / "synthetic-proc"
    own, other = proc / "41", proc / "42"
    own.mkdir(parents=True)
    other.mkdir()
    (own / "cmdline").write_bytes(b"python\0-m\0")
    (other / "comm").write_text("python3\n")
    target = tmp_path / "runtime-current"
    target.mkdir()
    stamp = target / "my-agent-release.json"
    stamp.write_text("{}")
    os.utime(stamp, ns=(2_000_000_000, 2_000_000_000))
    layout = fence.RuntimeLayout(target, tmp_path)

    monkeypatch.setattr(fence, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(fence, "_linux_clock", lambda: fence._LinuxClock(0, 10_000_000_000))
    monkeypatch.setattr(fence, "_LINUX_ANCHOR", None)
    monkeypatch.setattr(fence._BirthInventory, "_proc", proc)

    def run(record, *, exit_on_read=False, own_ticks=300):
        (own / "stat").write_text(_stat(41, "S", own_ticks))
        (other / "stat").write_text(record)
        attempts = []

        def readlink(path):
            if path == own / "exe":
                return str(target / "bin/python")
            assert path == other / "exe"
            attempts.append(path)
            if exit_on_read:
                (other / "stat").write_text(_stat(42, "Z"))
            raise FileNotFoundError

        monkeypatch.setattr(fence, "os", SimpleNamespace(
            getpid=lambda: 41, geteuid=lambda: proc.stat().st_uid, scandir=os.scandir,
            readlink=readlink, sysconf=lambda key: {"SC_CLK_TCK": 100, "SC_ARG_MAX": 4096}[key]))
        result = fence.discover_runtime_processes(layout, inventory_factory=fence.HostInventory)
        return result, len(attempts)

    return run


@pytest.mark.parametrize("state", ["Z", "X"])
def test_terminal_process_is_absent_before_image_lookup(scan, state):
    result, attempts = scan(_stat(42, state))
    assert result.status == "ready"
    assert [item.pid for item in result.targets] == [41]
    assert not result.old and not result.foreign_python and not result.unattributed
    assert attempts == 0


def test_live_python_without_image_still_blocks(scan):
    result, attempts = scan(_stat(42, "S"))
    assert result.status == "visibility_unknown"
    assert attempts == 1


def test_exit_during_image_lookup_is_rechecked(scan):
    result, attempts = scan(_stat(42, "S"), exit_on_read=True)
    assert attempts == 1
    assert result.status == "ready"
    assert [item.pid for item in result.targets] == [41]
    assert not result.old and not result.foreign_python and not result.unattributed


@pytest.mark.parametrize("record", [_stat(43, "Z"), _stat(42, "X", 0), "42 (python3) Z\n"])
def test_terminal_state_still_requires_exact_pid_and_birth(scan, record):
    result, attempts = scan(record)
    assert result.status == "inventory_gap"
    assert attempts == 0


def test_terminal_process_does_not_clear_old_runtime(scan):
    result, _ = scan(_stat(42, "Z", name="worker ) name"), own_ticks=100)
    assert result.status == "old_runtime_alive"
    assert [(item.pid, item.reason) for item in result.old] == [(41, "started_before_release")]
