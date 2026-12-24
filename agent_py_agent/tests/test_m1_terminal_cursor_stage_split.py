"""同一条慢日志保留外层计时；游标各步、线程 CPU 和进程计数都只覆盖原 cursor。"""
from __future__ import annotations

import json
import logging
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import io, loop_health, recovery
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.cli import gateway_loops

_STEPS = ("state", "restat", "prepare", "lock", "validate", "write", "release", "retry")


@pytest.fixture(autouse=True)
def _legacy_disk_layout():
    with kept_files.writable_process_scope(False):
        yield


def _run_page(tmp_path, monkeypatch, caplog, target, *, busy=False, unavailable=False):
    paths = gateway_paths_from_root(tmp_path / "private-owner" / "gateway")
    paths.terminal.mkdir(parents=True)
    cursor = paths.root / "projection_state" / "terminal_cursor.json"
    dispatcher = object.__new__(gateway_loops._RequestDispatcher)
    dispatcher._commit_background_segment = lambda operation, watermark: operation()
    dispatcher.paths = paths
    dispatcher.bootstrap_agent = SimpleNamespace(config=SimpleNamespace(retention_scan_slice_ms=250))
    dispatcher._terminal_projection_startup = False
    # 只推进慢日志的假钟；产品的原片预算与末次写预算各自冻结，不依赖主机是否繁忙。
    base = time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: base)
    now = [base]
    calls = []
    seen = []

    def charge(name):
        seen.append(name)
        if name == target:
            now[0] += 56.0

    def thread_cpu():
        calls.append(("thread", tuple(seen)))
        return 11.0 + len(seen) / 64

    def usage(who):
        calls.append((who, tuple(seen)))
        if unavailable:
            raise OSError("private-counter-error")
        n = len(seen)
        return SimpleNamespace(ru_majflt=51 + n, ru_nvcsw=99 + n * 2, ru_nivcsw=777 + n * 3)

    clock = SimpleNamespace(monotonic=lambda: now[0], thread_time=thread_cpu, time=time.time)
    monkeypatch.setattr(gateway_loops, "time", clock)
    monkeypatch.setattr(loop_health, "time", clock)
    monkeypatch.setattr(loop_health, "resource", SimpleNamespace(RUSAGE_SELF=12, getrusage=usage), raising=False)
    monkeypatch.setattr(gateway_loops.gc_pause_meter, "pause_ms_between", lambda *_: 2.5)

    def page(*args, **kwargs):
        now[0] += 0.25  # 不属于游标。
        charge("candidate")
        return (("private-request", 1),), None

    def probe(module, attribute, name, *, when=lambda: True):
        original = getattr(module, attribute)

        def measured(*args, **kwargs):
            if when():
                charge(name)
            return original(*args, **kwargs)

        monkeypatch.setattr(module, attribute, measured)

    index = recovery.RecoveryPendingIndex(paths.root)
    with index.connect():
        pass
    monkeypatch.setattr(recovery, "_recorded_terminal_page", page)
    monkeypatch.setattr(recovery, "_refresh_terminal_discovery", lambda *a, **kw: True)
    monkeypatch.setattr(recovery, "_ack_terminal_projection", lambda *a: True)
    probe(recovery.RecoveryPendingIndex, "terminal_work_state", "state")
    probe(recovery, "_terminal_directory_stamp", "restat", when=lambda: "state" in seen)
    probe(recovery, "_terminal_projection_cursor_unchanged", "prepare")
    probe(io, "_read_json_dict_unlocked_report", "validate", when=lambda: "lock" in seen)
    probe(io, "write_private_json_file_atomic_no_newline_unlocked", "write")
    lock = io._private_json_lock
    gate = recovery._TERMINAL_RETRY_GATE

    @contextmanager
    def measured_lock(path, **kwargs):
        assert path == cursor and kwargs == {"blocking": False}
        charge("lock")
        if busy:
            raise BlockingIOError("private-busy")
        with lock(path, **kwargs):
            yield
        charge("release")

    class MeasuredGate:
        def __enter__(self):
            if "state" in seen:
                charge("retry")
            return gate.__enter__()

        def __exit__(self, *args):
            return gate.__exit__(*args)

    monkeypatch.setattr(io, "_private_json_lock", measured_lock)
    monkeypatch.setattr(recovery, "_TERMINAL_RETRY_GATE", MeasuredGate())
    with caplog.at_level(logging.WARNING, logger=gateway_loops.__name__):
        delay = dispatcher._run_segment(gateway_loops._PROJECTION_SITE, gateway_loops.LoopErrorBackoff(),
                                        dispatcher._project_terminals_once, lane=True)
    assert delay == 0 and dispatcher._projection_page_deferred is busy
    if busy:
        assert not cursor.exists()
    else:
        saved = json.loads(cursor.read_text())
        assert saved["last_name"] == "private-request.json" and saved["caught_up"]
    lines = [r.getMessage() for r in caplog.records if "GATEWAY_DISPATCH_SEGMENT_SLOW" in r.getMessage()]
    return lines, seen, calls


def _timings(value):
    return {key: int(ms) for key, ms in (item.split(":") for item in value.split(","))}


@pytest.mark.parametrize("target", _STEPS)
def test_cursor_substeps_are_not_added_to_the_outer_total(tmp_path, monkeypatch, caplog, target):
    lines, seen, calls = _run_page(tmp_path, monkeypatch, caplog, target)
    assert seen == ["candidate", *_STEPS]
    line, = lines
    assert "private-" not in line and str(tmp_path) not in line
    fields = dict(item.split("=") for item in line.split()[1:])
    assert fields["segment"] == "gateway_terminal_projection.iteration"
    assert fields["gc_overlap_ms"] == "2.500"
    outer = _timings(fields["stages"])
    assert outer["cursor"] == 56000 and sum(outer.values()) == int(fields["elapsed_ms"]) == 56250
    assert _timings(fields["cursor_stages"]) == {f"cursor.{s}": 56000 if s == target else 0 for s in _STEPS}
    assert float(fields["cursor_thread_cpu_ms"]) == 125
    assert fields["cursor_process_majflt"] == "8"
    assert fields["cursor_process_nvcsw"] == "16"
    assert fields["cursor_process_nivcsw"] == "24"
    assert calls == [(source, positions) for positions in (("candidate",), tuple(seen)) for source in ("thread", 12)]


def test_busy_lock_does_not_claim_a_write_or_fabricate_missing_counters(tmp_path, monkeypatch, caplog):
    lines, seen, _ = _run_page(tmp_path, monkeypatch, caplog, "lock", busy=True, unavailable=True)
    assert seen == ["candidate", "state", "restat", "prepare", "lock", "retry"]
    line, = lines
    assert "cursor.lock:56000" in line and "cursor.write" not in line and "private-" not in line
    assert "cursor_thread_cpu_ms=78.125" in line
    for counter in ("majflt", "nvcsw", "nivcsw"):
        assert f"cursor_process_{counter}=unknown" in line


def test_fast_page_stays_quiet(tmp_path, monkeypatch, caplog):
    lines, seen, _ = _run_page(tmp_path, monkeypatch, caplog, None)
    assert seen == ["candidate", *_STEPS]
    assert not lines and "cursor_" not in caplog.text
