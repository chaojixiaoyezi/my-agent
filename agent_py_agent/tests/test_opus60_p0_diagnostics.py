"""60-TUI 0.6 回归：卡住线程优先的分块栈转储（不受 100 线程上限）、专用有上限的转储文件、SIGUSR1 不再写进
gateway.log、后台主循环卡死记录、逐请求时间线。

现场：tick_wedged 的 faulthandler 转储封顶 100 个线程，正好漏掉派发线程；SIGUSR1 大段栈写进 gateway.log 触发轮转。
"""

from __future__ import annotations

import json
import os
import sys
import threading
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import hang_diagnostics, request_timeline
from agent_py_agent.cli import gateway_loops, gateway_process


@pytest.fixture
def many_threads():
    release = threading.Event()
    started = threading.Barrier(161)

    def park():
        started.wait(10)
        release.wait(30)

    threads = [threading.Thread(target=park, name=f"filler-{index}", daemon=True) for index in range(159)]
    stalled = threading.Thread(target=park, name="fake-dispatcher", daemon=True)
    for thread in [*threads, stalled]:
        thread.start()
    started.wait(10)
    yield stalled
    release.set()
    for thread in [*threads, stalled]:
        thread.join(5)


def _dump_text(root):
    return (root / hang_diagnostics.GATEWAY_HANG_DUMP_FILENAME).read_text(encoding="utf-8")


def test_stalled_thread_first_and_no_100_thread_cap(tmp_path, many_threads):
    count = hang_diagnostics.write_python_thread_dump(tmp_path, title="t", stalled_ident=many_threads.ident)
    text = _dump_text(tmp_path)
    assert count >= 161
    first_thread_line = next(line for line in text.splitlines() if "Thread " in line)
    assert first_thread_line.startswith("[stalled-thread-first] Thread fake-dispatcher")
    assert sum(1 for line in text.splitlines() if line.startswith("Thread filler-")) == 159


def test_capture_hang_facts_self_dump_uses_stalled_first(tmp_path, many_threads):
    facts = hang_diagnostics.capture_gateway_hang_facts(tmp_path, os.getpid(), stage="tick_wedged",
                                                        send_sigusr1=False, stalled_thread_ident=many_threads.ident)
    assert facts["dumped_threads"] >= 161 and facts["sigusr1_sent"] is False
    assert "[stalled-thread-first] Thread fake-dispatcher" in _dump_text(tmp_path)


def test_dump_file_is_size_capped(tmp_path, monkeypatch):
    path = tmp_path / hang_diagnostics.GATEWAY_HANG_DUMP_FILENAME
    path.write_bytes(b"x" * 4096)
    monkeypatch.setattr(hang_diagnostics, "GATEWAY_HANG_DUMP_MAX_BYTES", 1024)
    hang_diagnostics.write_python_thread_dump(tmp_path, title="after-cap")
    text = _dump_text(tmp_path)
    assert text.startswith("--- truncated at ") and "x" * 100 not in text
    assert "after-cap" in text


def test_sigusr1_dump_goes_to_dedicated_file_not_stderr(tmp_path, capsys):
    dumper = gateway_process._GatewayStackDumper(tmp_path)
    dumper._dump_to_file()
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "Gateway SIGUSR1 thread dump:" in err
    assert "Traceback" not in err and 'File "' not in err
    text = _dump_text(tmp_path)
    assert "Gateway SIGUSR1 Python thread dump" in text and 'File "' in text


def test_background_main_stall_record(tmp_path, many_threads, monkeypatch):
    paths = SimpleNamespace(root=tmp_path, log=tmp_path / "gateway.log")
    events = []
    monkeypatch.setattr(gateway_loops, "log_gateway_event", lambda agent, name, payload: events.append(name))
    health = {"background_main_stalled": True, "background_main_stall_reason": "tick_wedged",
              "background_main_progress_age_s": 130.0, "background_main_stall_timeout_s": 120.0}
    gateway_loops._record_background_main_stall(paths, None, health, many_threads.ident)
    log_lines = paths.log.read_text(encoding="utf-8").splitlines()
    assert len(log_lines) == 1 and log_lines[0].startswith("[gateway-background-main-stalled] ")
    assert events == ["gateway_background_main_stalled"]
    if getattr(sys, "_is_gil_enabled", lambda: True)():
        assert "[stalled-thread-first] Thread fake-dispatcher" in _dump_text(tmp_path)
    else:
        report = json.loads(_dump_text(tmp_path))
        assert report["thread_dump_scope"] == "observer_thread" and report["stalled_thread_ident"] == many_threads.ident
        assert "_record_background_main_stall" in {site[1] for site in report["observer_stack"]}


def test_request_timeline_records_stage_gaps(caplog):
    request_timeline.stamp("gwreq-1", "admitted", 100.0)
    request_timeline.stamp("gwreq-1", "first_model_call", 101.5)
    request_timeline.stamp("gwreq-1", "first_model_call", 150.0)  # 只记第一次
    request_timeline.stamp("gwreq-1", "body_end", 110.0)
    with caplog.at_level("INFO", logger=request_timeline.__name__):
        record = request_timeline.complete("gwreq-1", at=110.25)
    assert record["admitted_to_first_model_call_s"] == 1.5
    assert record["first_model_call_to_body_end_s"] == 8.5
    assert record["body_end_to_terminal_visible_s"] == 0.25
    assert any("GATEWAY_REQUEST_TIMELINE request_id=gwreq-1" in item.getMessage() for item in caplog.records)
    assert request_timeline.complete("gwreq-1") is not None  # 已丢弃，只剩 terminal_visible
    request_timeline.stamp("", "admitted")
    request_timeline.stamp("gwreq-2", "unknown-stage")
    assert "gwreq-2" not in request_timeline._TIMELINES


def test_claim_publishes_accepted_and_claimed_milestones(tmp_path, caplog):
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths
    from agent_py_agent.agent.gateway_parts.queue_service import (
        claim_request,
        ensure_gateway_folders,
    )
    from agent_py_agent.agent.settings import AgentConfig

    agent = SimpleAgent(AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False), tmp_path)
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    request_id = "gwreq-claim-milestones"
    accepted_at = 1_000_000.0
    path = paths.inbox / f"{request_id}.json"
    write_json_file_atomic(path, {"id": request_id, "kind": "ask", "status": "pending", "goal": "g",
                                  "created_at": accepted_at})
    claim = claim_request(paths, path)
    assert claim is not None and claim.request_id == request_id
    timeline = dict(request_timeline._TIMELINES[request_id])
    assert timeline["accepted"] == accepted_at and timeline["claimed"] > accepted_at
    request_timeline.stamp(request_id, "admitted", timeline["claimed"] + 0.5)
    with caplog.at_level("INFO", logger=request_timeline.__name__):
        record = request_timeline.complete(request_id, at=timeline["claimed"] + 2.0)
    assert record["accepted_to_claimed_s"] == round(timeline["claimed"] - accepted_at, 3)
    assert record["claimed_to_admitted_s"] == 0.5
    assert any(request_id in item.getMessage() for item in caplog.records)


def test_stamp_claim_ignores_missing_or_bad_times():
    request_timeline.stamp_claim("gwreq-bad", {"created_at": "x", "lease_started_at": None})
    assert "gwreq-bad" not in request_timeline._TIMELINES
    request_timeline.stamp_claim("gwreq-fallback", {"submitted_at": 5.0, "lease_started_at": 6.0})
    assert request_timeline._TIMELINES.pop("gwreq-fallback") == {"accepted": 5.0, "claimed": 6.0}


def test_request_timeline_is_bounded(monkeypatch):
    monkeypatch.setattr(request_timeline, "REQUEST_TIMELINE_MAX_ENTRIES", 3)
    for index in range(10):
        request_timeline.stamp(f"bounded-{index}", "admitted", float(index))
    assert len([key for key in request_timeline._TIMELINES if key.startswith("bounded-")]) <= 3

@pytest.mark.parametrize("lane", ["dispatcher", "background_main"])
def test_gil_free_automatic_stall_captures_only_the_observer(tmp_path, monkeypatch, lane):
    reads = []

    def forbidden():
        reads.append(True)
        raise AssertionError("自动转储进入了其他线程的 Python 帧")

    monkeypatch.setattr(sys, "_is_gil_enabled", lambda: False, raising=False)
    monkeypatch.setattr(sys, "_current_frames", forbidden)
    events = []
    monkeypatch.setattr(gateway_loops, "log_gateway_event", lambda _agent, name, payload: events.append((name, payload)))
    paths = SimpleNamespace(root=tmp_path, log=tmp_path / "gateway.log")
    release = threading.Event()
    worker = threading.Thread(target=release.wait)
    worker.start()
    try:
        if lane == "dispatcher":
            gateway_loops._record_dispatcher_stall(paths, None, {"dispatcher_stall_reason": "tick_wedged",
                                                  "dispatcher_thread_ident": worker.ident})
        else:
            gateway_loops._record_background_main_stall(paths, None, {"background_main_stall_reason": "tick_wedged"},
                                                       worker.ident)
        record = json.loads(_dump_text(tmp_path))
        assert reads == [] and record["thread_dump_scope"] == "observer_thread" and record["dumped_threads"] == 1
        assert record["stalled_thread_ident"] == worker.ident != record["observer_thread_ident"] == threading.get_ident()
        assert {"status", "wchan_top", "pressure"} <= record.keys() and "observer_stack" not in events[0][1]
        assert any(site[1] == f"_record_{lane}_stall" and site[2] > 0 for site in record["observer_stack"])
        assert str(tmp_path) not in json.dumps(record)
        if os.name == "posix":
            assert (tmp_path / hang_diagnostics.GATEWAY_HANG_DUMP_FILENAME).stat().st_mode & 0o777 == 0o600
        assert events[0][1]["sigusr1_sent"] is False and events[0][1]["dumped_threads"] == 1
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive()
