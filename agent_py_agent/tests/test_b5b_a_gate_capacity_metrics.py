# LLM: Batch 5B 复审接受项 A 组（T5B-01/06/10/12/18/21/27）的回归：内存准入闸的样本次序、短暂失败与小内存水位，
#   cgroup 读不全的样本口径，replace() 后容量键与参数中心预览同一口径，最近窗口直方图的新行与表满快路径。
#   全部用可控样本函数、时钟与测试画像，不读真实内存、不起网关。
# 模块用途: 回归 B5B-A 组修复。
from __future__ import annotations

import copy
import dataclasses
import threading

import pytest

from agent_py_agent.agent.common import capacity_profile as cp
from agent_py_agent.agent.common import memory_headroom as mh
from agent_py_agent.agent.observability import health_metrics as hm
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.tests.test_s5_a_capacity_auto import _profile

MIB = 1024 ** 2
GIB = 1024 ** 3
# 有效内存 100 GiB：暂停水位 5 GiB，放行水位 8 GiB。
MEMORY = 100 * GIB
_WORKERS = "gateway_http_max_request_workers"
_OUTSTANDING = "gateway_http_max_outstanding_requests"
_RING = "gateway_event_hub_ring_events"


# 函数用途: 构造一份可用的内存样本。
def _sample(available, total=MEMORY):
    return {"available_bytes": int(available), "total_bytes": int(total), "footprint_bytes": 1,
            "source": "test", "error": ""}


# 类用途: 按调用顺序给出样本的可控采样函数；None 表示这一次读不到。
class _Script:
    def __init__(self, *values):
        self.values = list(values)

    def __call__(self):
        value = self.values.pop(0)
        return mh._unavailable("test_unreadable") if value is None else _sample(value)


# 函数用途: 建一个按给定时刻序列采样的闸门，返回 (闸门, 时钟列表)。
def _gate(*values, memory=MEMORY):
    clock = [0.0]
    gate = mh.MemoryAdmissionGate(requested=100, memory_bytes=memory, reader=_Script(*values), clock=lambda: clock[0])
    return gate, clock


# 函数用途: 推进时钟并采样一次，返回闸门状态。
def _step(gate, clock, at):
    clock[0] = at
    gate.refresh()
    return gate.status()["state"]


# LLM: T5B-06：锁外读样本慢过采样间隔时，另一线程已采纳了更新的样本；迟到的旧样本必须被丢弃，不能把 held 改回放行。
def test_a_late_sample_cannot_overwrite_a_newer_one():
    started, release = threading.Event(), threading.Event()
    clock = [100.0]

    def reader():
        if not started.is_set():
            started.set()
            release.wait(10)
            return _sample(60 * GIB)
        return _sample(1 * GIB)

    gate = mh.MemoryAdmissionGate(requested=100, memory_bytes=MEMORY, reader=reader, clock=lambda: clock[0])
    slow = threading.Thread(target=gate.refresh)
    slow.start()
    assert started.wait(10)
    clock[0] = 102.0
    gate.refresh()
    release.set()
    slow.join(10)
    status = gate.status()
    assert (status["state"], status["available_bytes"]) == ("held", 1 * GIB)
    assert gate.admit_new_work() == mh.MEMORY_HOLD_REASON


# LLM: T5B-10：held 之后一次读不到不让闸门整批放行；滞回带里的下一份有效样本仍是 held，到放行水位才进 ramp。
def test_a_decided_hold_survives_a_transient_failure_and_keeps_hysteresis():
    gate, clock = _gate(1 * GIB, None, 6 * GIB, 9 * GIB)
    assert _step(gate, clock, 0.0) == "held"
    assert _step(gate, clock, 1.0) == "held"
    assert gate.admit_new_work() == mh.MEMORY_HOLD_REASON
    status = gate.status()
    assert (status["available_bytes"], status["sample_age_seconds"]) == (1 * GIB, 1.0)  # 仍是最后一份有效样本
    assert _step(gate, clock, 2.0) == "held"  # 6 GiB 在滞回带内（暂停 5 GiB、放行 8 GiB）
    assert _step(gate, clock, 3.0) == "ramp"
    assert gate.status()["effective"] == mh.MEMORY_HEADROOM_RAMP_INITIAL_COUNT


# LLM: T5B-10：持续读不到超过有界时效照旧按未知打开；恢复后的第一份有效样本经 held 进 ramp，不直接 open。
def test_persistent_failure_still_fails_open_and_recovery_goes_through_ramp():
    gate, clock = _gate(1 * GIB, None, None, None, None, 50 * GIB)
    assert _step(gate, clock, 0.0) == "held"
    for at in (1.0, 2.0, 3.0):
        assert _step(gate, clock, at) == "held"
    assert _step(gate, clock, 4.0) == "unknown"
    assert gate.admit_new_work() == ""
    assert _step(gate, clock, 5.0) == "ramp"
    status = gate.status()
    assert status["effective"] == mh.MEMORY_HEADROOM_RAMP_INITIAL_COUNT
    assert status["transitions"] == {"held": 1, "released": 1}


# LLM: 从未判定过（open / unknown）的闸门照旧：读不到就是 unknown 打开，恢复后直接按样本判定。
def test_an_undecided_gate_keeps_the_original_fail_open_rule():
    gate, clock = _gate(50 * GIB, None, 50 * GIB)
    assert _step(gate, clock, 0.0) == "open"
    assert _step(gate, clock, 1.0) == "unknown"
    assert _step(gate, clock, 2.0) == "open"


# LLM: T5B-12：小内存宿主上暂停水位 < 放行水位，且放行水位可达；停下后空闲回升就能放行。1 GiB 及以上结果不变。
@pytest.mark.parametrize("memory", [256 * MIB, 320 * MIB, 512 * MIB, 768 * MIB])
def test_small_memory_watermarks_stay_ordered_and_reachable(memory):
    gate, clock = _gate(memory=memory)
    hold, release = gate._watermarks_locked(memory)
    assert 0 < hold < release <= int(memory * mh.MEMORY_HEADROOM_RELEASE_MAX_PERCENT / 100)
    assert hold <= int(memory * mh.MEMORY_HEADROOM_HOLD_MAX_PERCENT / 100)
    gate._reader = lambda: _sample(int(memory * 0.05), memory)
    assert _step(gate, clock, 0.0) == "held"
    gate._reader = lambda: _sample(int(memory * 0.5), memory)
    assert _step(gate, clock, 1.0) == "ramp"


@pytest.mark.parametrize(("memory", "expected"), [
    (1 * GIB, (256 * MIB, 384 * MIB)),
    (4 * GIB, (256 * MIB, 384 * MIB)),
    (MEMORY, (int(MEMORY * 0.05), int(MEMORY * 0.05) + int(MEMORY * 0.03))),
])
def test_watermarks_from_one_gib_up_are_unchanged(memory, expected):
    gate, _clock = _gate(memory=memory)
    assert gate._watermarks_locked(None) == expected


# LLM: T5B-12：运行中缩小的 cgroup 上限按样本里的有效总量算水位，不再沿用启动时画像的大内存。
def test_a_shrunk_live_total_drives_the_watermarks():
    gate, _clock = _gate(memory=MEMORY)
    assert gate._watermarks_locked(512 * MIB) == (128 * MIB, 192 * MIB)
    assert gate._watermarks_locked(MEMORY) == (int(MEMORY * 0.05), int(MEMORY * 0.05) + int(MEMORY * 0.03))


# LLM: T5B-27：有有限上限却读不到用量的 cgroup 层级让整份样本不可用并写明原因；读得到时按工作集口径取较小者；
#   无上限（max）的层级照旧跳过。
def test_a_finite_cgroup_level_with_unreadable_usage_is_not_reported_as_host_headroom():
    files = {
        "/proc/meminfo": "MemTotal: 16777216 kB\nMemAvailable: 8388608 kB\n",
        "/proc/self/cgroup": "0::/svc\n",
        "/sys/fs/cgroup/svc/memory.max": "1073741824\n",
        "/proc/self/statm": "10 4 1\n",
    }
    sample = mh._linux_sample(files.get)
    assert (sample["available_bytes"], sample["error"]) == (None, "cgroup_unreadable")
    files["/sys/fs/cgroup/svc/memory.current"] = "805306368\n"
    files["/sys/fs/cgroup/svc/memory.stat"] = "inactive_file 268435456\n"
    sample = mh._linux_sample(files.get)
    assert sample["available_bytes"] == 1073741824 - (805306368 - 268435456)
    assert (sample["total_bytes"], sample["source"], sample["error"]) == (1073741824, "meminfo+cgroup", "")
    files["/sys/fs/cgroup/svc/memory.max"] = "max\n"
    del files["/sys/fs/cgroup/svc/memory.current"]
    sample = mh._linux_sample(files.get)
    assert (sample["available_bytes"], sample["source"]) == (8388608 * 1024, "meminfo")


# 函数用途: 安装一份测试画像（conftest 让每条用例从无画像开始，monkeypatch 测完复原）。
@pytest.fixture
def host(monkeypatch):
    def install(**kwargs):
        monkeypatch.setattr(cp, "_PROFILE", _profile(**kwargs))
        return cp._PROFILE

    return install


# LLM: T5B-01：replace() 改大请求线程数时，未改的 auto 停泊容量按 auto 重新解析并随之抬升，与参数中心预览一致；
#   原先沿用旧生效值 256 会让严格校验直接报错。
def test_replace_with_more_workers_lifts_the_untouched_auto_outstanding(host):
    host(nofile=1256)
    config = AgentConfig()
    assert config._capacity_resolution[_OUTSTANDING]["source"] == "auto"
    replaced = dataclasses.replace(config, gateway_http_max_request_workers=512)
    assert replaced.gateway_http_max_outstanding_requests == 512
    assert cp.effective_capacity_value(replaced, _OUTSTANDING) == 512
    assert replaced._capacity_resolution[_OUTSTANDING] == {
        "requested": "auto", "effective": 512, "source": "auto", "reason": "request_workers"}


# LLM: T5B-01：改了上游键（每用户在途上限）后，事件中心 ring 这类派生 auto 键按新值重算，不冻在 replace 前。
def test_replace_rederives_dependent_auto_keys(host):
    host(nofile=1256)
    config = AgentConfig()
    changed = dataclasses.replace(config, gateway_user_inflight_limit=3000)
    assert changed.gateway_event_hub_ring_events == cp.effective_capacity_value(changed, _RING)
    assert changed.gateway_event_hub_ring_events == cp.EVENT_HUB_RING_MAX_COUNT
    assert changed._capacity_resolution[_RING]["source"] == "auto"


# LLM: T5B-01：被 FD 预算截断的显式键经无关字段的 replace() 后仍保留原请求值与 fd_budget 理由（first_saturated 不丢）。
def test_replace_keeps_fd_budget_provenance_of_explicit_keys(host):
    host(nofile=1256)
    config = AgentConfig(gateway_http_max_request_workers=1024, gateway_http_max_outstanding_requests=4096)
    before = copy.deepcopy(config._capacity_resolution)
    replaced = dataclasses.replace(config, access_mode="workspace-write")
    assert replaced._capacity_resolution == before
    assert replaced._capacity_resolution[_OUTSTANDING]["requested"] == 4096
    cp.record_config_capacity(replaced)
    assert cp.capacity_profile_status()["first_saturated"]["resource"] == "fd_budget"


# 类用途: 计数进入次数的锁替身，用来证明快路径不取登记锁。
class _CountingLock:
    def __init__(self):
        self.lock, self.entered = threading.Lock(), 0

    def __enter__(self):
        self.entered += 1
        return self.lock.__enter__()

    def __exit__(self, *exc):
        return self.lock.__exit__(*exc)


# LLM: T5B-18：新行建好就把当前槽记为本时段；另一个新标签在它第一次写入前到来，也不能把它当空闲行换掉。
def test_a_brand_new_row_is_not_evicted_before_its_first_write():
    histogram = hm.WindowedHistogram("t", window_seconds=60.0, max_labels=1)
    epoch = int(1000.0 // histogram._slot_seconds)
    first = histogram._new_row("a", epoch)
    histogram._new_row("b", epoch)
    assert histogram._rows.get("a") is first
    histogram.observe(0.001, "a", now=1000.0)
    snapshot = histogram.snapshot(now=1000.0)
    assert snapshot["a"]["count"] == 1 and snapshot[hm.OVERFLOW_LABEL]["count"] == 0


# LLM: T5B-21：本时段已确认表满且没有空闲行时，新标签不取登记锁、不扫表，直接计入 other；时段推进、旧行空闲后
#   新标签照常换入自己的行（结果与原规则一致）。
def test_a_full_table_sends_new_labels_to_overflow_without_the_registry_lock():
    histogram = hm.WindowedHistogram("t", window_seconds=60.0, max_labels=2)
    for label in ("a", "b", "c"):
        histogram.observe(0.001, label, now=1000.0)
    counting = histogram._lock = _CountingLock()
    for index in range(5):
        histogram.observe(0.001, f"late-{index}", now=1001.0)
    assert counting.entered == 0
    assert histogram.snapshot(now=1001.0)[hm.OVERFLOW_LABEL]["count"] == 6
    entered = counting.entered
    later = 1000.0 + histogram.window_seconds + histogram._slot_seconds
    histogram.observe(0.001, "fresh", now=later)
    assert "fresh" in histogram._rows and counting.entered == entered + 1
