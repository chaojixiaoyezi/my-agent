"""双渠道文件队列统计与宿主租约的并发合同。"""
from __future__ import annotations

import os
import threading
import time
from queue import Queue
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import io as gateway_io
from agent_py_agent.agent.gateway_parts import process_lease
from agent_py_agent.agent.gateway_parts.daemon_metadata import build_process_identity
from agent_py_agent.agent.gateway_parts.inbox_fairness import gateway_inbox_owner
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import claim_request, ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.request_client import GatewayAskParams, submit_gateway_ask
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.cli import gateway_loops

KEPT_VIEW = False


@pytest.fixture(autouse=True)
def _legacy_disk_layout():
    with kept_files.writable_process_scope(False):
        yield


@pytest.fixture(params=["local/main", "feishu/user/ou_wave_l"])
def owner_queue(tmp_path, request):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    ensure_gateway_folders(paths)
    params = GatewayAskParams(prompt="心跳队列统计合同回归", chat_session_id="wave-l", save=False)
    expected_owner = ("local", "main", "main")
    if request.param.startswith("feishu/"):
        expected_owner = ("feishu", "user", "ou_wave_l")
        params.channel = "feishu"
        params.channel_user_id = params.canonical_user_id = "ou_wave_l"
        params.channel_chat_type = "p2p"
        params.channel_chat_id = "oc_wave_l"
    _, processing, _ = submit_gateway_ask(paths, params=params)
    claim = claim_request(paths, processing)
    assert claim is not None
    _, pending, _ = submit_gateway_ask(paths, params=params)
    for path in (pending, claim.path):
        assert gateway_inbox_owner(gateway_io.read_json_file(path)) == expected_owner
    return paths, pending, claim.path


def test_counts_and_oldest_share_each_directory_scan(monkeypatch, owner_queue):
    paths, pending, processing = owner_queue
    now = 2_000_000_000.0
    os.utime(pending, (now - 9, now - 9))
    os.utime(processing, (now - 23, now - 23))
    opened = []
    real_scandir = os.scandir

    def record_scandir(path):
        opened.append(path)
        return real_scandir(path)

    monkeypatch.setattr(gateway_io, "time", SimpleNamespace(time=lambda: now))
    with monkeypatch.context() as scan_patch:
        scan_patch.setattr(gateway_io.os, "scandir", record_scandir)
        stats = gateway_io.gateway_queue_stats(paths)

    assert opened == [paths.inbox, paths.processing]
    assert stats is not None
    assert stats.sampled_at == now
    assert stats.counts() == {"pending": 1, "processing": 1}
    assert stats.ages() == {"oldest_pending_age_seconds": 9.0, "oldest_processing_age_seconds": 23.0}


def test_blocked_stats_keep_publishing_fresh_lease_and_leave_shutdown_free(monkeypatch, owner_queue):
    paths, _, _ = owner_queue
    tick_done = Queue()
    next_tick = Queue()
    current_time = 2_000_000_000.0
    worker = Queue()
    unblock = threading.Event()

    class ControlledStop(threading.Event):
        def wait(self, timeout=None):
            tick_done.put(timeout)
            next_tick.get(timeout=5)
            return self.is_set()

    def blocked_stats(*args, **kwargs):
        worker.put(threading.current_thread())
        assert unblock.wait(10)
        return original_stats(*args, **kwargs)

    original_stats = gateway_io.gateway_queue_stats
    monkeypatch.setattr(gateway_io, "gateway_queue_stats", blocked_stats)
    monkeypatch.setattr(gateway_loops, "time", SimpleNamespace(time=lambda: current_time, monotonic=time.monotonic))
    monkeypatch.setattr(process_lease, "time", SimpleNamespace(time=lambda: current_time, monotonic=time.monotonic))
    pid = os.getpid()
    identity = build_process_identity(pid)
    context = SimpleNamespace(
        paths=paths,
        agent=SimpleNamespace(subagents=SimpleNamespace(workspace=paths.root)),
        process_identity=identity,
        process_started_at=current_time,
    )
    stop = ControlledStop()
    heartbeat = threading.Thread(target=gateway_loops._gateway_heartbeat_loop, args=(context, stop), daemon=True)
    heartbeat.start()
    stats_thread = None
    try:
        stats_thread = worker.get(timeout=5)
        # 网关文件心跳为 10 秒，独立于单请求的 5 秒续租；仍验证五次发布。
        interval = 10.0
        for tick in range(5):
            elapsed = tick * interval
            assert tick_done.get(timeout=5) == interval
            row = gateway_io.read_json_file(paths.heartbeat)
            assert row["updated_at"] == context.process_started_at + elapsed
            assert row["queue_stats_sampled_at"] is None
            assert worker.empty()
            assert process_lease.claim_process_lease(paths, identity) is not None
            if tick < 4:
                current_time += interval
                next_tick.put(None)

        assert stats_thread.is_alive()
        assert worker.empty()
        stop.set()
        next_tick.put(None)
        heartbeat.join(timeout=5)
        assert not heartbeat.is_alive()

        gateway_loops._write_gateway_heartbeat(paths, context.agent, status="stopped", pid=pid, context=context)
        terminal = paths.heartbeat.read_bytes()
        unblock.set()
        stats_thread.join(timeout=5)
        assert not stats_thread.is_alive()
        assert paths.heartbeat.read_bytes() == terminal
        assert gateway_io.read_json_file(paths.heartbeat)["status"] == "stopped"
        assert process_lease.claim_process_lease(paths, identity) is None
    finally:
        stop.set()
        unblock.set()
        next_tick.put(None)
        heartbeat.join(timeout=5)
        if stats_thread is not None:
            stats_thread.join(timeout=5)
