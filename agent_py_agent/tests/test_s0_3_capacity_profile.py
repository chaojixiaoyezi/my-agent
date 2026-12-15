"""S0-3：启动时的宿主容量画像与 NOFILE 提升。

Gateway 从不调用 setrlimit，NOFILE 取决于启动方式（launchd 软限常见 256，systemd 1024），容量规划无从谈起。
这里钉住：
- §2.2 的派生公式（三档硬件的期望值取自总方案表）；
- setrlimit 逐级回退、从不降低软限、全部失败也不阻断；
- cgroup v2 的 CPU / 内存限制与读取失败原因；
- /status 与启动日志的展示。
"""
from __future__ import annotations

import json
import logging
import os
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import capacity_profile as cp
from agent_py_agent.cli import gateway_process
from agent_py_agent.tests._gateway_status_sampling import sample_status_once
from agent_py_agent.tests.test_gateway_admission_wait import _paths

GIB = 1024 ** 3

# 总方案 §2.2 表：macOS 18C/128G（F=245,760）、Linux 32C/128G、Linux 64C/256G（F=262,144）。
# 60TUI-W1：sqlite_db_max 由 clamp(2×C, 24, 进程上限/4) 改为 clamp(4×C, 24, 进程上限/4)（单 owner 高并发实测 36 被打满），
#   sqlite_db_cache 仍是其 1/4；进程上限与 FD 预留不变。
EXPECTED = {
    (18, 128 * GIB, 245760): {
        "fd_reserve": 3840, "sqlite_process_max": 288, "sqlite_db_max": 72, "sqlite_db_cache": 18,
        "sqlite_process_cache": 144, "http_request_workers": 72, "http_listen_backlog": 576,
        "http_control_lane_workers": 10, "http_status_lane_workers": 4, "http_stop_lane_workers": 4,
        "http_ready_shards": 4, "gateway_ready_workers": 9, "http_outstanding_requests": 1152,
        "native_stream_max": 2048, "native_stream_writers": 18, "global_inflight": 500, "user_inflight": 128,
        "inbox_global_pending": 250, "owner_pool_max": 307, "owner_construction_slots": 4,
        "core_resident_threads": 18, "subprocess_concurrency": 18, "cache_total_budget_bytes": 2147483648,
        "runner_inflight": 500,
    },
    (32, 128 * GIB, 262144): {
        "fd_reserve": 4096, "sqlite_process_max": 512, "sqlite_db_max": 128, "sqlite_db_cache": 32,
        "sqlite_process_cache": 256, "http_request_workers": 128, "http_listen_backlog": 1024,
        "http_control_lane_workers": 16, "http_status_lane_workers": 8, "http_stop_lane_workers": 8,
        "http_ready_shards": 8, "gateway_ready_workers": 16, "http_outstanding_requests": 2048,
        "native_stream_max": 2048, "native_stream_writers": 32, "global_inflight": 512, "user_inflight": 128,
        "inbox_global_pending": 256, "owner_pool_max": 307, "owner_construction_slots": 8,
        "core_resident_threads": 32, "subprocess_concurrency": 32, "cache_total_budget_bytes": 2147483648,
        "runner_inflight": 512,
    },
    (64, 256 * GIB, 262144): {
        "fd_reserve": 4096, "sqlite_process_max": 1024, "sqlite_db_max": 256, "sqlite_db_cache": 64,
        "sqlite_process_cache": 512, "http_request_workers": 256, "http_listen_backlog": 2048,
        "http_control_lane_workers": 32, "http_status_lane_workers": 16, "http_stop_lane_workers": 16,
        "http_ready_shards": 16, "gateway_ready_workers": 32, "http_outstanding_requests": 4096,
        "native_stream_max": 4096, "native_stream_writers": 64, "global_inflight": 1024, "user_inflight": 256,
        "inbox_global_pending": 512, "owner_pool_max": 614, "owner_construction_slots": 16,
        "core_resident_threads": 64, "subprocess_concurrency": 64, "cache_total_budget_bytes": 2147483648,
        "runner_inflight": 1024,
    },
}


@pytest.mark.parametrize("shape", sorted(EXPECTED))
def test_derived_values_match_the_plan_table(shape):
    derived = cp.derive_capacity(*shape)
    assert {name: row["value"] for name, row in derived.items()} == EXPECTED[shape]


def test_existing_defaults_are_floors_and_kernel_backlog_cap_is_reported():
    derived = cp.derive_capacity(2, 4 * GIB, 245760, somaxconn=128)
    assert derived["http_request_workers"] == {"value": 32, "bound": "floor"}
    assert derived["global_inflight"] == {"value": 500, "bound": "floor"}
    assert derived["owner_pool_max"] == {"value": 128, "bound": "floor"}
    assert cp.derive_capacity(18, 128 * GIB, 245760, somaxconn=128)["http_listen_backlog"] == {
        "value": 128, "bound": "somaxconn"}


def test_small_fd_budget_truncates_with_reason():
    derived = cp.derive_capacity(64, 256 * GIB, 1024)
    assert derived["sqlite_process_max"]["bound"] == "fd_budget"
    assert derived["sqlite_process_max"]["value"] < 128
    assert all(row["value"] >= 1 for row in derived.values())


class _FakeResource:
    RLIMIT_NOFILE = 8
    RLIM_INFINITY = -1

    def __init__(self, soft, hard, refuse_above=None):
        self.limits = [soft, hard]
        self.refuse_above = refuse_above
        self.calls = []

    def getrlimit(self, _kind):
        return tuple(self.limits)

    def setrlimit(self, _kind, limits):
        self.calls.append(limits)
        if self.refuse_above is not None and limits[0] > self.refuse_above:
            raise ValueError("not allowed to raise maximum limit")
        self.limits = list(limits)


def _with_resource(monkeypatch, fake, platform_cap=None):
    import sys

    monkeypatch.setitem(sys.modules, "resource", fake)
    monkeypatch.setattr(cp, "_platform_fd_cap", lambda: platform_cap)


def test_soft_limit_rises_to_the_smallest_cap(monkeypatch):
    fake = _FakeResource(256, 524288)
    _with_resource(monkeypatch, fake, platform_cap=245760)
    result = cp.raise_nofile_soft_limit()
    assert result["reason"] == "raised" and result["requested"] == 245760
    assert result["effective"] == 245760 and result["usable"] == 245760
    assert fake.limits == [245760, 524288]


def test_refused_targets_step_down_and_never_lower_the_soft_limit(monkeypatch):
    fake = _FakeResource(1024, -1, refuse_above=40000)
    _with_resource(monkeypatch, fake)
    result = cp.raise_nofile_soft_limit()
    assert result["reason"] == "raised_after_step_down"
    assert [attempt["target"] for attempt in result["attempts"]] == [262144, 131072, 65536]
    assert result["effective"] == 32768
    refused = _FakeResource(1024, -1, refuse_above=1024)
    _with_resource(monkeypatch, refused)
    result = cp.raise_nofile_soft_limit()
    assert result["reason"] == "setrlimit_refused" and result["effective"] == 1024
    assert refused.limits == [1024, -1]


def test_sufficient_soft_limit_is_left_alone_and_kernel_cap_bounds_usable(monkeypatch):
    fake = _FakeResource(1048576, -1)
    _with_resource(monkeypatch, fake, platform_cap=245760)
    result = cp.raise_nofile_soft_limit()
    assert result["reason"] == "already_sufficient" and fake.calls == []
    assert result["effective"] == 1048576 and result["usable"] == 245760


def _linux_cgroup(monkeypatch, files, *, leaf_exists=True):
    monkeypatch.setattr(cp.sys, "platform", "linux")
    monkeypatch.setattr(cp, "_read_text", lambda path: files.get(path))
    monkeypatch.setattr(cp.os.path, "isdir", lambda path: leaf_exists)


def test_cgroup_cpu_and_memory_limits_win_when_tighter(monkeypatch):
    _linux_cgroup(monkeypatch, {
        "/proc/self/cgroup": "0::/svc/gateway",
        "/sys/fs/cgroup/svc/gateway/cpu.max": "350000 100000",
        "/sys/fs/cgroup/svc/cpu.max": "max 100000",
        "/sys/fs/cgroup/svc/gateway/memory.max": str(8 * GIB),
        "/sys/fs/cgroup/svc/memory.max": "max",
    })
    monkeypatch.setattr(cp.os, "process_cpu_count", lambda: 64, raising=False)
    assert cp.effective_cpu_count() == (4, "cgroup", [])
    monkeypatch.setattr(cp.os, "sysconf", lambda name: {"SC_PAGE_SIZE": 4096, "SC_PHYS_PAGES": 64 * GIB // 4096}[name])
    assert cp.effective_memory_bytes() == (8 * GIB, "cgroup", [])


def test_unreadable_cgroup_falls_back_with_reason(monkeypatch):
    _linux_cgroup(monkeypatch, {"/proc/self/cgroup": "0::/svc/gateway"}, leaf_exists=False)
    monkeypatch.setattr(cp.os, "process_cpu_count", lambda: 64, raising=False)
    count, source, reasons = cp.effective_cpu_count()
    assert (count, source, reasons) == (64, "affinity", ["cgroup_unreadable"])


@pytest.fixture
def fresh_profile(monkeypatch):
    monkeypatch.setattr(cp, "_PROFILE", None)
    monkeypatch.setattr(cp, "raise_nofile_soft_limit", lambda: {
        "before": 256, "hard": None, "platform_cap": 245760, "requested": 245760, "attempts": [],
        "effective": 245760, "reason": "raised", "usable": 245760})
    monkeypatch.setattr(cp, "effective_cpu_count", lambda: (18, "physical", []))
    monkeypatch.setattr(cp, "effective_memory_bytes", lambda: (128 * GIB, "physical", []))
    monkeypatch.setattr(cp, "_somaxconn", lambda: 128)


def test_startup_initializes_once_and_logs_the_nofile_outcome(fresh_profile, caplog, capsys):
    assert cp.capacity_profile_status() is None
    with caplog.at_level(logging.INFO, logger=gateway_process._initialize_capacity_profile.__module__):
        gateway_process._initialize_capacity_profile()
        gateway_process._initialize_capacity_profile()
    records = [record for record in caplog.records if hasattr(record, "capacity_profile")]
    assert len(records) == 2 and records[0].capacity_profile is records[1].capacity_profile
    assert "nofile=256->245760" in records[0].getMessage()
    lines = [line for line in capsys.readouterr().out.splitlines() if line.startswith("[gateway-capacity-profile]")]
    assert len(lines) == 2 and "nofile=256->245760 usable=245760 reason=raised" in lines[0]
    status = cp.capacity_profile_status()
    assert status["derived"]["sqlite_process_max"]["value"] == 288 and status["applied"] is False
    status["derived"]["sqlite_process_max"]["value"] = 0
    assert cp.capacity_profile_status()["derived"]["sqlite_process_max"]["value"] == 288


def test_status_page_reports_the_profile(fresh_profile, tmp_path):
    cp.initialize_capacity_profile()
    paths = _paths(tmp_path)
    for folder in (paths.inbox, paths.processing):
        folder.mkdir(parents=True)
    paths.state.write_text(json.dumps({"status": "running", "pid": os.getpid(), "started_at": time.time()}))
    sent = []
    sample_status_once(SimpleNamespace(_send_json=lambda status, body: sent.append((status, body))), SimpleNamespace(paths=paths))
    body = sent[-1][1]
    assert body["capacity_profile"]["inputs"]["nofile"]["reason"] == "raised"
    assert body["capacity_profile"]["inputs"]["cpu"] == {"value": 18, "source": "physical"}
    json.dumps(body)
