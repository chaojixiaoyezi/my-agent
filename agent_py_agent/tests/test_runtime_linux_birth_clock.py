"""固定的双时钟、单个合成进程和内存发布戳；不读取宿主进程、不启停服务。"""
from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import runtime_process_discovery as discovery
from agent_py_agent.agent.common.runtime_launch_paths import Evidence
from agent_py_agent.agent.user_space import storage_export as export

_SECOND = 1_000_000_000
_EPOCH = 100 * _SECOND + 371
_PID = 41
_TICKS = 1200
_START = _EPOCH + 12 * _SECOND


@pytest.fixture
def synth(tmp_path, monkeypatch):
    proc = tmp_path / "synthetic-proc"
    entry = proc / str(_PID)
    entry.mkdir(parents=True)
    (entry / "cmdline").write_bytes(b"python\0-m\0")
    clock = SimpleNamespace(epoch=_EPOCH, boot=20 * _SECOND, stamp=_START - 10 * _SECOND)

    def birth(ticks):
        (entry / "stat").write_text(f"{_PID} (worker) S " + "0 " * 18 + f"{ticks}\n")

    class Layout(discovery.RuntimeLayout):
        def stamp(self):
            return 1, 2, clock.stamp

    layout = Layout(tmp_path / "runtime-current", tmp_path)
    birth(_TICKS)
    monkeypatch.setattr(discovery, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(discovery, "time", SimpleNamespace(
        time_ns=lambda: clock.boot + clock.epoch, clock_gettime_ns=lambda _: clock.boot, CLOCK_BOOTTIME=7))
    monkeypatch.setattr(discovery, "_LINUX_ANCHOR", None, raising=False)
    monkeypatch.setattr(discovery._BirthInventory, "_proc", proc)
    monkeypatch.setattr(discovery, "os", SimpleNamespace(
        getpid=lambda: _PID, geteuid=lambda: proc.stat().st_uid, scandir=lambda _: os.scandir(proc),
        readlink=lambda _: str(layout.target / "bin/python"),
        sysconf=lambda key: {"SC_CLK_TCK": 100, "SC_ARG_MAX": 4096}[key]))
    monkeypatch.setattr(export, "os", SimpleNamespace(getpid=lambda: _PID))
    monkeypatch.setattr(export, "time", SimpleNamespace(monotonic_ns=lambda: 11))

    def scan(*, published=False):
        if published:
            image = Evidence("target", Path(layout.target.name), "exec_path")
            return discovery.discover_runtime_processes(
                layout, published_images={_PID: discovery.PublishedImage(_TICKS, image)})
        return discovery.discover_runtime_processes(layout, inventory_factory=discovery.HostInventory)

    def publish():
        return export.ExportObservation(scan(), True, 11)

    return SimpleNamespace(clock=clock, birth=birth, layout=layout, scan=scan, publish=publish)


def test_same_ticks_keep_exact_nanoseconds(synth):
    starts = []
    for index in range(20):
        synth.clock.boot += 10_000
        synth.clock.epoch = _EPOCH + (-1) ** index * index * 97
        starts.append(discovery.HostInventory().start_ns(_PID))
    assert starts == [_START] * 20
    assert synth.scan(published=True).targets[0].start_ns == _START


def test_fresh_observations_preserve_the_exporter(synth):
    exporter, = synth.scan().targets
    synth.clock.epoch += 887
    assert export.ExportFence(exporter, synth.publish).check() is None
    synth.birth(_TICKS + 1)
    successor, = synth.scan().targets
    assert successor.start_ns == _START + _SECOND // 100
    assert successor != exporter


@pytest.mark.parametrize("seconds", [-5, -1, 1, 5])
def test_step_begins_a_new_stable_clock(synth, seconds):
    first, = synth.scan().targets
    synth.clock.epoch += seconds * _SECOND
    second, = synth.scan().targets
    assert second.start_ns == _START + seconds * _SECOND
    assert second != first
    synth.clock.epoch += 111
    assert synth.scan().targets == (second,)
    assert export.ExportFence(second, synth.publish).check() is None
    with pytest.raises(export.OwnerStateError, match="^OWNER_STATE_EXPORT_FENCE_NOT_ALONE$"):
        export.ExportFence(first, synth.publish).check()


def test_calibration_is_a_value_bound_to_one_clock_period(synth):
    first, = synth.scan().targets
    synth.clock.boot += _SECOND
    synth.clock.epoch += 5 * _SECOND
    assert synth.scan().targets[0].start_ns == _START + 5 * _SECOND
    synth.clock.boot += _SECOND
    synth.clock.epoch = _EPOCH
    current, = synth.scan().targets
    assert current.start_ns == first.start_ns
    assert current != first
    assert export.ExportFence(current, synth.publish).check() is None


def test_observation_must_finish_in_its_initial_clock_period(synth):
    previous = discovery.HostInventory()
    synth.clock.epoch += _SECOND
    assert synth.scan().status == "ready"
    result = discovery.discover_runtime_processes(synth.layout, inventory_factory=lambda: previous)
    assert result.status == "identity_changed"


@pytest.mark.parametrize("published", [False, True])
@pytest.mark.parametrize("stamp_delta,drift,old", [
    (500_000_000, 0, True), (-500_000_000, 0, False), (0, 0, False),
    (-500_000_000, -750_000_000, True), (500_000_000, 750_000_000, True),
    (-1_000_000_000, -999_999_999, False),
])
def test_both_estimates_must_reach_release(synth, published, stamp_delta, drift, old):
    assert discovery.HostInventory().start_ns(_PID) == _START
    synth.clock.epoch += drift
    synth.clock.stamp = _START + stamp_delta
    result = synth.scan(published=published)
    if old:
        assert result.status == "old_runtime_alive" and not result.targets
        assert result.old[0].reason == "started_before_release"
        assert result.old[0].start_ns == _START
    else:
        assert result.status == "ready" and not result.old
        assert result.targets[0].start_ns == _START
