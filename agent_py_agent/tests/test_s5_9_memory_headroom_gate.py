# LLM: 用可控的样本函数与时钟驱动内存准入闸，不读真实内存（只有平台冒烟测读一次本机样本）；临时队列加替身 submit，
#   不启动真实 Gateway。模块级闸门每个测试都 monkeypatch 回原值，未武装是默认状态。
# 模块用途: 回归 S5-9 新工作内存余量准入闸：低余量只留待领不拒绝、滞回、渐进放行、续跑/恢复/插话不受闸、
#   未知信号打开、采样按间隔共用、/status 字段与 Gateway 启动武装。
from __future__ import annotations

import json
import os
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import capacity_profile as cp
from agent_py_agent.agent.common import memory_headroom as mh
from agent_py_agent.agent.gateway_parts import request_worker as rw
from agent_py_agent.tests.test_gateway_admission_wait import _paths

GIB = 1024 ** 3
# 有效内存 100 GiB：暂停水位 5 GiB，放行水位 8 GiB。
MEMORY = 100 * GIB


class _Reader:
    def __init__(self, available):
        self.available, self.calls = available, 0

    def __call__(self):
        self.calls += 1
        if self.available is None:
            return mh._unavailable("test_unreadable")
        return {"available_bytes": int(self.available), "total_bytes": MEMORY, "footprint_bytes": 123,
                "source": "test", "error": ""}


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def tick(self, seconds=mh.MEMORY_HEADROOM_SAMPLE_INTERVAL_SECONDS):
        self.now += seconds


@pytest.fixture()
def armed(monkeypatch):
    monkeypatch.setattr(mh, "_GATE", None)
    clock, reader = _Clock(), _Reader(50 * GIB)

    def arm(requested=500):
        gate = mh.MemoryAdmissionGate(requested=requested, memory_bytes=MEMORY, reader=reader, clock=clock)
        monkeypatch.setattr(mh, "_GATE", gate)
        return gate

    return SimpleNamespace(arm=arm, clock=clock, reader=reader)


@pytest.fixture()
def fresh_admission(monkeypatch):
    admission = rw.GatewayAdmission()
    monkeypatch.setattr(rw, "admission", admission)
    return admission


def _enqueue(paths, request_id, user, created_at, **extra):
    paths.inbox.mkdir(parents=True, exist_ok=True)
    payload = {"id": request_id, "kind": "ask", "goal": "g", "user_id": user, "created_at": created_at, **extra}
    (paths.inbox / f"{request_id}.json").write_text(json.dumps(payload), encoding="utf-8")


def _dispatch(paths, submitted):
    limits = rw.AdmissionLimits(user_inflight=500, global_inflight=500)
    return rw.dispatch_pending_requests(paths, limits, lambda claim, _user, _conversation: submitted.append(claim.stem))


def _pending(paths):
    return sorted(path.stem for path in paths.inbox.glob("*.json"))


def test_low_headroom_keeps_new_work_pending_and_admits_nothing(tmp_path, armed, fresh_admission):
    armed.reader.available = 2 * GIB
    gate = armed.arm()
    paths = _paths(tmp_path)
    base = time.time() - 50
    for index in range(3):
        _enqueue(paths, f"n{index}", f"user-{index}", base + index)
    submitted = []
    assert _dispatch(paths, submitted) == 0 and submitted == []
    # 不拒绝、不失败：请求原样留在 pending，带结构化等待原因，准入账一个名额都没占。
    assert _pending(paths) == ["n0", "n1", "n2"] and fresh_admission.snapshot()["total"] == 0
    reasons = {json.loads(path.read_text())["admission_wait_reason"] for path in paths.inbox.glob("*.json")}
    assert reasons == {mh.MEMORY_HOLD_REASON}
    assert not paths.processing.exists() or not list(paths.processing.iterdir())
    status = gate.status()
    assert (status["state"], status["effective"], status["reason"]) == ("held", 0, "memory_headroom_low")
    assert status["held_new_work_count"] == 3 and status["transitions"] == {"held": 1, "released": 0}


def test_recovery_above_the_release_watermark_releases_new_work_gradually(tmp_path, armed, fresh_admission):
    armed.reader.available = 2 * GIB
    armed.arm()
    paths = _paths(tmp_path)
    base = time.time() - 50
    for index in range(20):
        _enqueue(paths, f"r{index:02d}", f"user-{index}", base + index)
    submitted = []
    assert _dispatch(paths, submitted) == 0
    armed.reader.available = 9 * GIB
    armed.clock.tick()
    initial = mh.MEMORY_HEADROOM_RAMP_INITIAL_COUNT
    assert _dispatch(paths, submitted) == initial
    # 同一采样周期内额度用完就不再放行（也不重读样本）；下一个充足周期额度翻倍。
    assert _dispatch(paths, submitted) == 0 and armed.reader.calls == 2
    armed.clock.tick()
    assert _dispatch(paths, submitted) == 2 * initial
    armed.clock.tick()
    assert _dispatch(paths, submitted) == 20 - 3 * initial
    assert sorted(submitted) == [f"r{index:02d}" for index in range(20)] and _pending(paths) == []


def test_hysteresis_band_prevents_flapping_and_pauses_expansion(armed):
    gate = armed.arm()
    seen = []
    for available in (6, 4.9, 6, 7.9, 5.1, 8, 7, 5.5, 8, 4.9):
        armed.reader.available = available * GIB
        gate.refresh()
        armed.clock.tick()
        status = gate.status()
        seen.append((status["state"], status["effective"]))
    initial = mh.MEMORY_HEADROOM_RAMP_INITIAL_COUNT
    assert seen == [("open", 500), ("held", 0), ("held", 0), ("held", 0), ("held", 0), ("ramp", initial),
                    ("ramp", initial), ("ramp", initial), ("ramp", 2 * initial), ("held", 0)]
    assert gate.status()["transitions"] == {"held": 2, "released": 1}


def test_ramp_reaches_fully_open_and_allowance_is_spent_only_with_a_slot(armed, fresh_admission):
    gate = armed.arm(requested=10)
    armed.reader.available = 1 * GIB
    gate.refresh()
    armed.clock.tick()
    armed.reader.available = 20 * GIB
    gate.refresh()
    assert gate.status()["ramp_left"] == mh.MEMORY_HEADROOM_RAMP_INITIAL_COUNT
    assert fresh_admission.try_acquire_report("u", 1, 500, new_work_gate=gate.admit_new_work) == ""
    for _ in range(3):
        # 被每用户上限挡住的请求不消耗恢复期额度：内存闸在其余各层都放行后才判。
        assert fresh_admission.try_acquire_report("u", 1, 500, new_work_gate=gate.admit_new_work) == "user_inflight"
    assert gate.status()["ramp_left"] == mh.MEMORY_HEADROOM_RAMP_INITIAL_COUNT - 1
    states = []
    for _ in range(3):
        armed.clock.tick()
        gate.refresh()
        states.append((gate.status()["state"], gate.status()["effective"]))
    assert states == [("ramp", 8), ("ramp", 10), ("open", 10)]


def test_held_gate_never_delays_continuations_recovery_or_steers(tmp_path, armed, fresh_admission):
    armed.reader.available = 1 * GIB
    armed.arm()
    paths = _paths(tmp_path)
    base = time.time() - 50
    _enqueue(paths, "fresh", "user-a", base)
    _enqueue(paths, "requeued", "user-b", base + 1, requeued_at=base + 2)
    _enqueue(paths, "recovery", "user-c", base + 2, priority="recovery")
    # 已带取消标记的排队请求靠认领走收口（request_worker 认领后按取消收尾），内存闸不能把它扣在 pending。
    _enqueue(paths, "cancelled", "user-d", base + 3, cancel_requested=True)
    submitted = []
    _dispatch(paths, submitted)
    assert sorted(submitted) == ["cancelled", "recovery", "requeued"] and _pending(paths) == ["fresh"]
    fresh = {"execution_attempt_id": "", "lease_epoch": 0}
    assert rw._deferrable_new_request({"kind": "ask"}, fresh)
    assert not rw._deferrable_new_request({"kind": "ask", "metadata": {"expected_turn_id": "t-1"}}, fresh)
    assert not rw._deferrable_new_request({"kind": "background"}, fresh)
    assert not rw._deferrable_new_request({"kind": "ask"}, {"execution_attempt_id": "a-1", "lease_epoch": 1})
    assert rw._memory_gated_request({"kind": "ask"}, fresh)
    assert not rw._memory_gated_request({"kind": "ask", "cancel_requested": True}, fresh)
    assert rw._deferrable_new_request({"kind": "ask", "cancel_requested": True}, fresh)  # executor_overflow 口径不变


@pytest.mark.parametrize("failure", ["unreadable", "raises"])
def test_unknown_signal_keeps_the_gate_open_and_says_why(tmp_path, armed, fresh_admission, failure):
    armed.reader.available = None
    gate = armed.arm()
    if failure == "raises":
        gate._reader = lambda: (_ for _ in ()).throw(OSError("probe"))
    paths = _paths(tmp_path)
    base = time.time() - 50
    for index in range(2):
        _enqueue(paths, f"u{index}", f"user-{index}", base + index)
    submitted = []
    assert _dispatch(paths, submitted) == 2
    status = gate.status()
    expected = "test_unreadable" if failure == "unreadable" else "reader_error:OSError"
    assert (status["state"], status["effective"], status["reason"]) == ("unknown", 500, f"signal_unavailable:{expected}")


def test_unarmed_process_keeps_todays_behavior(tmp_path, monkeypatch, fresh_admission):
    monkeypatch.setattr(mh, "_GATE", None)
    assert mh.memory_gate_for_new_work() is None
    assert mh.memory_admission_status() == {"state": "unarmed", "requested": None, "effective": None,
                                            "reason": "not_armed"}
    paths = _paths(tmp_path)
    _enqueue(paths, "plain", "user-a", time.time() - 5)
    submitted = []
    assert _dispatch(paths, submitted) == 1 and submitted == ["plain"]


def test_sampling_is_shared_and_at_most_once_per_interval(armed):
    gate = armed.arm()
    barrier = threading.Barrier(8)

    def hammer():
        barrier.wait()
        for _ in range(50):
            mh.refresh_memory_admission_gate()
            gate.admit_new_work()
            mh.memory_admission_status()

    threads = [threading.Thread(target=hammer) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert armed.reader.calls == 1
    armed.clock.tick(mh.MEMORY_HEADROOM_SAMPLE_INTERVAL_SECONDS / 2)
    mh.memory_admission_status()
    assert armed.reader.calls == 1
    armed.clock.tick(mh.MEMORY_HEADROOM_SAMPLE_INTERVAL_SECONDS / 2)
    mh.refresh_memory_admission_gate()
    assert armed.reader.calls == 2


def test_status_page_publishes_requested_effective_and_reason(tmp_path, armed):
    from agent_py_agent.agent.gateway_parts.http_handlers import handle_status

    armed.reader.available = 3 * GIB
    armed.arm(requested=640)
    paths = _paths(tmp_path)
    for folder in (paths.inbox, paths.processing):
        folder.mkdir(parents=True)
    paths.state.write_text(json.dumps({"status": "running", "pid": os.getpid(), "started_at": time.time()}))
    server = SimpleNamespace(paths=paths, server=SimpleNamespace(_deferred=SimpleNamespace(parked_count=lambda: 0)),
                             business_stream_pool=SimpleNamespace(active_count=0))
    sent = []
    handle_status(SimpleNamespace(_send_json=lambda status, body: sent.append((status, body))), server)
    status, body = sent[-1]
    gate = body["memory_gate"]
    assert status == 200 and gate["state"] == "held"
    assert (gate["requested"], gate["effective"], gate["reason"]) == (640, 0, "memory_headroom_low")
    assert (gate["available_bytes"], gate["hold_below_bytes"], gate["release_at_bytes"]) == (3 * GIB, 5 * GIB, 8 * GIB)
    assert (gate["footprint_bytes"], gate["source"], gate["memory_bytes"]) == (123, "test", MEMORY)


def test_durable_admission_holds_new_work_before_the_durable_decision(tmp_path, armed, monkeypatch):
    from agent_py_agent.agent.gateway_parts import multiprocess_admission

    armed.reader.available = 1 * GIB
    armed.arm().refresh()
    decisions, waits = [], []
    monkeypatch.setattr(rw, "_durable_request_owner", lambda _gate, _payload: "owner")
    monkeypatch.setattr(multiprocess_admission, "session_scope_for_request", lambda _payload: "scope")
    monkeypatch.setattr(rw, "_durable_admission_decision",
                        lambda _paths, request, *_rest: decisions.append(request.path.stem) or
                        {"status": "blocked", "reason": "durable_busy"})
    monkeypatch.setattr(rw, "_record_admission_wait",
                        lambda request, **kwargs: waits.append((request.path.stem, kwargs["reason"])))
    lane = (rw.AdmissionLimits(user_inflight=8, global_inflight=500), None, SimpleNamespace())
    fresh = rw._PendingGatewayRequest(tmp_path / "new.json", {"id": "new", "kind": "ask", "user_id": "u"})
    resumed = rw._PendingGatewayRequest(tmp_path / "old.json",
                                        {"id": "old", "kind": "ask", "user_id": "u", "requeued_at": 5.0})
    assert rw._admit_and_submit_durable(tmp_path, fresh, lane) == "blocked"
    assert rw._admit_and_submit_durable(tmp_path, resumed, lane) == "blocked"
    assert waits == [("new", mh.MEMORY_HOLD_REASON), ("old", "durable_busy")] and decisions == ["old"]


def test_linux_sample_takes_the_tightest_cgroup_working_set():
    files = {
        "/proc/meminfo": "MemTotal:       134217728 kB\nMemFree:          1000 kB\nMemAvailable:    67108864 kB\n",
        "/proc/self/cgroup": "0::/system.slice/gw.service\n",
        "/sys/fs/cgroup/system.slice/gw.service/memory.max": "max\n",
        "/sys/fs/cgroup/system.slice/memory.max": f"{8 * GIB}\n",
        "/sys/fs/cgroup/system.slice/memory.current": f"{7 * GIB}\n",
        "/sys/fs/cgroup/system.slice/memory.stat": f"anon 100\ninactive_file {GIB}\nactive_file 5\n",
        "/proc/self/statm": "1000 300 100 1 0 200 0\n",
    }
    sample = mh._linux_sample(files.get)
    # 工作集 = 7 GiB − 1 GiB 非活跃文件页，余量 = 8 GiB 上限 − 6 GiB。
    assert (sample["available_bytes"], sample["total_bytes"], sample["source"]) == (2 * GIB, 8 * GIB, "meminfo+cgroup")
    assert sample["footprint_bytes"] == 200 * os.sysconf("SC_PAGE_SIZE")
    host_only = mh._linux_sample({key: value for key, value in files.items() if "cgroup" not in key}.get)
    assert (host_only["available_bytes"], host_only["total_bytes"], host_only["source"]) == (64 * GIB, 128 * GIB, "meminfo")
    assert mh._linux_sample({}.get)["error"] == "meminfo_unreadable"


def test_darwin_used_memory_matches_activity_monitor():
    assert mh._darwin_used_pages(internal=1000, purgeable=100, wired=50, compressed=25) == 975
    assert mh._darwin_used_pages(internal=10, purgeable=20, wired=5, compressed=0) == 5


@pytest.mark.skipif(not (sys.platform == "darwin" or sys.platform.startswith("linux")), reason="no reader here")
def test_real_platform_sample_is_sane():
    sample = mh.read_memory_sample()
    assert sample["error"] == "" and type(sample["available_bytes"]) is int and type(sample["total_bytes"]) is int
    assert 0 <= sample["available_bytes"] <= sample["total_bytes"]
    assert type(sample["footprint_bytes"]) is int and 0 < sample["footprint_bytes"] < sample["total_bytes"]


def test_gateway_startup_arms_the_gate_from_the_capacity_profile(monkeypatch):
    from agent_py_agent.agent import owner_scoped_pool
    from agent_py_agent.cli import gateway_process

    monkeypatch.setattr(mh, "_GATE", None)
    monkeypatch.setattr(cp, "_PROFILE", {"inputs": {"memory": {"bytes": 64 * GIB, "source": "physical"}},
                                         "derived": {}, "reasons": [], "applied": False})
    monkeypatch.setattr(owner_scoped_pool, "apply_owner_construction_slots", lambda: 4)
    gateway_process._apply_capacity_auto(SimpleNamespace(gateway_global_inflight_limit=640, _capacity_resolution={}))
    status = mh.memory_admission_gate().status()
    assert (status["requested"], status["memory_bytes"]) == (640, 64 * GIB)
    assert status["hold_below_bytes"] == int(64 * GIB * mh.MEMORY_HEADROOM_HOLD_PERCENT / 100)
