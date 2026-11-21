"""60-TUI 1.6 回归：Gateway 请求租约与会话认领续约共用唯一的租约到期堆 + 有界续约池，不再每请求/回合起线程。

现场：每个在途请求一条 gateway-lease-* 线程、认领续约另有 conversation-claim-renew_* 池线程，60 TUI 时线程数逼近上限。
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace

from agent_py_agent.agent.concurrency import lease_scheduler
from agent_py_agent.agent.conversation import run_claim
from agent_py_agent.agent.gateway_parts import lease_service
from agent_py_agent.agent.gateway_parts.io import (
    gateway_turn_transition,
    read_json_file,
    write_json_file,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root


def _agent():
    return SimpleNamespace(config=SimpleNamespace(gateway_processing_timeout_seconds=0.9))


def _request(tmp_path, index):
    path = Path(tmp_path) / "processing" / f"req-{index}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    with gateway_turn_transition(gateway_paths_from_root(tmp_path), path.stem):
        write_json_file(path, {"id": f"req-{index}", "status": "processing", "lease_epoch": 0})
    return path


def test_many_heartbeats_share_one_scheduler_and_bounded_pool(tmp_path):
    before = {thread.name for thread in threading.enumerate()}
    handles = []
    for index in range(40):
        path = _request(tmp_path, index)
        handles.append((path, *lease_service.start_lease_heartbeat(_agent(), path, request_id=f"req-{index}")))
    time.sleep(1.0)  # 间隔 0.3s：每个心跳至少续了两拍
    names = [thread.name for thread in threading.enumerate() if thread.name not in before]
    assert not [name for name in names if name.startswith("gateway-lease-")]
    assert len([name for name in names if name.startswith("lease-renew")]) <= lease_scheduler.LEASE_RENEW_WORKER_COUNT
    assert [name for name in names if name == "lease-scheduler"] in ([], ["lease-scheduler"])
    refreshed = sum(1 for path, _stop, _handle in handles if read_json_file(path).get("lease_heartbeat_at"))
    assert refreshed == len(handles)
    for _path, stop, handle in handles:
        stop.set()
    started = time.monotonic()
    for _path, _stop, handle in handles:
        handle.join(timeout=2)
        assert not handle.is_alive()
    assert time.monotonic() - started < 2.0, "停止后 join 不能等满一个间隔"
    assert not lease_service.get_active_heartbeat_request_ids() & {f"req-{index}" for index in range(40)}


def test_no_refresh_after_stop(tmp_path, monkeypatch):
    calls = []
    real = lease_service.refresh_processing_lease_report
    monkeypatch.setattr(lease_service, "refresh_processing_lease_report",
                        lambda *a, **k: calls.append(time.monotonic()) or real(*a, **k))
    path = _request(tmp_path, "stop")
    stop, handle = lease_service.start_lease_heartbeat(_agent(), path, request_id="req-stop")
    time.sleep(0.7)
    stop.set()
    handle.join(timeout=2)
    stopped_at, count = time.monotonic(), len(calls)
    time.sleep(0.8)
    assert count >= 1 and len(calls) == count and not [at for at in calls if at > stopped_at]


def test_lost_lease_stops_heartbeat(tmp_path):
    path = _request(tmp_path, "lost")
    stop, handle = lease_service.start_lease_heartbeat(_agent(), path, request_id="req-lost", lease_epoch=7)
    handle.join(timeout=3)  # 租约代次不符：首拍即停
    assert not handle.is_alive() and "req-lost" not in lease_service.get_active_heartbeat_request_ids()
    stop.set()


def test_claim_renewals_use_the_shared_scheduler():
    assert run_claim._CLAIM_TICKS is lease_scheduler.LEASE_TICKS
    assert run_claim._CLAIM_RENEWS is lease_scheduler.LEASE_RENEWS
