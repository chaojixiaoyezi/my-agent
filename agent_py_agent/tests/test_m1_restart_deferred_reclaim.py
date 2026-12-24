"""已重发的历史等待请求：暂时核不出会话钉住，不等于队列已空。"""
from __future__ import annotations

import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends.base import EchoBackend
from agent_py_agent.agent.gateway_parts import (
    recovery,
    request_context,
    request_history,
    request_ready_index,
    request_worker,
)
from agent_py_agent.agent.gateway_parts.io import read_json_file
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.queue_service import claim_request, ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.request_continuation import GatewayRequestContinuations
from agent_py_agent.agent.gateway_parts.request_event_hub import subscribe_dispatch_ready
from agent_py_agent.agent.io.projection_read_error import ProjectionReadUnavailableError
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.cli.gateway_loops import _RequestDispatcher
from agent_py_agent.cli.models import GatewayRunContext
from agent_py_agent.tests.test_gateway_restart_resume import _ask, _drive
from agent_py_agent.tests.test_m1_restart_admit_defer import _gateway, _install_echo


@pytest.fixture(autouse=True)
def _legacy_disk_layout():
    with kept_files.writable_process_scope(False):
        yield


def _park(base, paths, channel):
    rid, pending, _ = _ask(paths, base, channel, "合成首轮")
    request = read_json_file(pending)
    _install_echo(base, OwnerIdentity.local_main())
    if channel == "feishu":
        _install_echo(base, request_worker._resolve_request_owner_identity(base, request))
    agent = request_worker._resolve_request_agent(base, request)
    conversation = dict(request["conversation"], owner_id=agent.home_paths.owner_id)
    thread = agent.conversation_store.threads.get_or_create(conversation).thread_id
    request_history._queue_gateway_conversation_repair(
        agent, {}, SimpleNamespace(thread_id=thread), request_id="earlier-answer",
        role="assistant", content="较早的合成回执",
    )
    first = claim_request(paths, pending)
    with ThreadPoolExecutor(max_workers=4) as pool:
        _drive(base, paths, first, GatewayRequestContinuations(pool))
    parked = read_json_file(pending)
    assert recovery.history_preparation_waiting(parked) and parked["id"] == rid
    assert parked["deferred_reason"] == "GATEWAY_HISTORY_INDEX_PENDING"
    assert first.lease_epoch == 1 and not claim_request(paths, pending)
    return pending, parked


@pytest.mark.parametrize("channel", ["tui", "feishu"])
@pytest.mark.parametrize("failures", [0, 3])
def test_repaired_request_survives_published_pin_recheck_deadline(tmp_path, monkeypatch, channel, failures):
    monkeypatch.setattr(request_context, "_HISTORY_REPAIR_QUEUE", request_context._HistoryRepairQueue())
    monkeypatch.setattr(request_context, "_HISTORY_REPAIR_RUNNING", set())
    monkeypatch.setattr(request_context, "_HISTORY_REPAIR_FAILURES", OrderedDict())
    monkeypatch.setattr(request_worker, "admission", request_worker.GatewayAdmission())
    monkeypatch.setattr(request_worker, "GATEWAY_DISPATCH_LOCK_WAIT_SECONDS", 0.5)
    effects = []
    generate = EchoBackend.generate

    def answer(*args, **kwargs):
        effects.append(channel)
        return generate(*args, **kwargs)

    monkeypatch.setattr(EchoBackend, "generate", answer)
    base = _gateway(tmp_path)
    paths = gateway_paths(base)
    ensure_gateway_folders(paths)
    request_ready_index.reconcile_ready_slice(paths.inbox)
    host = _RequestDispatcher(GatewayRunContext(base, paths, tmp_path / "fixture.yaml"), paths)
    gate = host._scan_gate
    gate.ready_reconcile_in_background = True
    # 取真实驻留派发的池忙接手路径；不借 2 秒粗粒度时间戳保护、目录变化或冷启动对账兜底。
    monkeypatch.setattr(gate, "_COARSE_MTIME_GUARD_SECONDS", 0)
    monkeypatch.setattr(gate.claims, "_executor", SimpleNamespace(saturated=lambda: True))
    monkeypatch.setattr(gate.claims, "_ready_executor", SimpleNamespace(saturated=lambda: True))
    host._history_wait._next_at = time.monotonic() + 60
    dirty = request_ready_index.register_ready_dirty_waker(paths.inbox, lambda: None)
    unwatch = subscribe_dispatch_ready(paths, gate.mark_ready_index_changed)
    submitted = []

    def submit(claim, user, conversation):
        submitted.append(claim)
        request_worker.admission.release(user, conversation_key=conversation)

    def tick():
        return request_worker.dispatch_pending_requests(paths, host.limits, submit, gate)

    try:
        pending, parked = _park(base, paths, channel)
        gate._ready_index_changed.clear()
        end = time.monotonic() + 10
        while recovery.history_preparation_waiting(read_json_file(pending)):
            assert time.monotonic() < end
            if not request_context.maintain_gateway_history_repairs():
                time.sleep(0.01)
            host._history_wait.step(paths, base)
        ready = read_json_file(pending)
        assert ready["history_preparation_episode"]["last_observation"]["status"] == "ready"
        assert request_worker._history_ready_ticket(parked) == request_worker._history_ready_ticket(ready)
        assert [p for p, _ in request_ready_index.select_ready_requests(paths.inbox).candidates] == [pending]
        assert gate._ready_index_changed.is_set()
        original = request_ready_index._rechecked_conversation_pins
        probes = []

        def busy(*args, **kwargs):
            probes.append(kwargs["require_clean"])
            if len(probes) <= failures:
                raise ProjectionReadUnavailableError(
                    "synthetic deadline", reason="projection_read_deadline", retryable=True,
                )
            return original(*args, **kwargs)

        monkeypatch.setattr(request_ready_index, "_rechecked_conversation_pins", busy)
        for i in range(failures):
            assert tick() == 0
            assert not submitted and not effects and pending.is_file()
            assert probes == [False] * (i + 1)
            assert gate._next_due > time.time()
        assert tick() == 1
        [replacement] = submitted
        assert replacement.request_id == pending.stem and replacement.lease_epoch == 2
        assert replacement.source_payload["attempt_ready_at"] == ready["not_before_at"]
        assert not claim_request(paths, pending)
        gate.claims.note_history_ready(pending, parked)
        assert tick() == 0 and submitted == [replacement]
        with ThreadPoolExecutor(max_workers=4) as pool:
            _drive(base, paths, replacement, GatewayRequestContinuations(pool))
        result = read_json_file(paths.terminal / pending.name)
        assert result["terminal_response"]["ok"] and effects == [channel]
        assert result["id"] == pending.stem and result["owner_id"] == parked["owner_id"]
    finally:
        unwatch()
        dirty()
        host.shutdown()
        for pool in (host._ready_executor, host._executor, host._continuations._publish_executor):
            pool.shutdown(wait=True)
