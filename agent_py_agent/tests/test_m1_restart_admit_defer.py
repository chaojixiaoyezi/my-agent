"""会话历史是依赖，不是领取重试定时器。"""
from __future__ import annotations

import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends.base import EchoBackend
from agent_py_agent.agent.conversation import store_claims
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import (
    daemon_metadata,
    recovery,
    request_history,
    request_worker,
)
from agent_py_agent.agent.gateway_parts import request_context as history
from agent_py_agent.agent.gateway_parts.io import read_json_file
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.queue_service import claim_request, ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.request_continuation import GatewayRequestContinuations
from agent_py_agent.agent.gateway_parts.request_ready_index import select_ready_requests
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.settings.model_profiles import execute_model_profile_operation
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.cli.gateway_loops import _GatewayHistoryWaitSweep, _RequestDispatcher
from agent_py_agent.tests.test_gateway_restart_resume import (
    _ask,
    _drive,
    _interrupt_phase,
    _recover,
)
from agent_py_agent.tests.test_shutdown_turn_resume import _SR_PROFILE_ID


@pytest.fixture(autouse=True)
def local_repairs(monkeypatch):
    monkeypatch.setattr(history, "_HISTORY_REPAIR_QUEUE", history._HistoryRepairQueue())
    monkeypatch.setattr(history, "_HISTORY_REPAIR_RUNNING", set())
    monkeypatch.setattr(history, "_HISTORY_REPAIR_FAILURES", OrderedDict())


def _gateway(root):
    return SimpleAgent(AgentConfig(
        my_agent_home=str(root / "home"), model_backend="echo", stream_enabled=False,
        enable_plugins=False, gateway_per_user_owner_scoping=True, enable_self_learning=False,
        memory_curator_enabled=False, orphan_supervision_interval_seconds=0,
    ), root / "workspace")


def _install_echo(agent, owner):
    home = resolve_owner_home(agent.home_paths.root, owner)
    host = SimpleNamespace(config=agent.config, home_paths=home_paths_with_owner(agent.home_paths, home))
    assert execute_model_profile_operation(host, "add", {"profile_id": _SR_PROFILE_ID, "profile": {
        "model_backend": "echo", "model_name": "test", "transport": "offline", "capability": "agentic",
    }})["ok"]
    assert execute_model_profile_operation(host, "set_default", {"profile_id": _SR_PROFILE_ID})["ok"]


@pytest.mark.parametrize("channel,resume", [("tui", True), ("feishu", True), ("tui", False), ("feishu", False)])
def test_repair_completion_republishes_original_request_without_waiting_for_clock(
    tmp_path, monkeypatch, channel, resume,
):
    base = _gateway(tmp_path)
    paths = gateway_paths(base)
    ensure_gateway_folders(paths)
    rid, pending, _ = _ask(paths, base, channel, "续接同一个合成请求")
    owner = request_worker._resolve_request_owner_identity(base, read_json_file(pending))
    _install_echo(base, OwnerIdentity.local_main())
    if channel == "feishu":
        _install_echo(base, owner)
    if resume:
        original = claim_request(paths, pending)
        seen = []
        with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=4) as pool:
            turns = GatewayRequestContinuations(pool)
            _interrupt_phase(patch, "checkpoint", original, turns, [], seen)
            _drive(base, paths, original, turns)
        assert seen == ["checkpoint"]
        monkeypatch.setattr(store_claims, "process_identity_is_live", lambda _: False)
        monkeypatch.setattr(daemon_metadata, "process_identity_is_live", lambda _: False)
        base = _gateway(tmp_path)
        assert _recover(paths, base)["requeued"] == 1
        assert _recover(paths, base)["requeued"] == 0
    handoff = read_json_file(pending)
    agent = request_worker._resolve_request_agent(base, handoff)
    store = agent.conversation_store
    thread = (handoff["conversation_claim"]["thread_id"] if resume else
              store.threads.get_or_create(dict(handoff["conversation"], owner_id=agent.home_paths.owner_id)).thread_id)
    request_history._queue_gateway_conversation_repair(
        agent, {}, SimpleNamespace(thread_id=thread), request_id="earlier-answer",
        role="assistant", content="尚未入索引的旧回执",
    )
    # 旧代码的第一拍延时 100ms。冻结领取墙钟，不冻结后台维护预算，也不借周期对账兜底。
    clock = time.time()
    monkeypatch.setattr(recovery, "time", SimpleNamespace(time=lambda: clock, monotonic=time.monotonic))
    sweep = _GatewayHistoryWaitSweep()
    sweep.step(paths, base)
    sweep._next_at = time.monotonic() + 60
    effects = []
    generate = EchoBackend.generate

    def answer(*args, **kwargs):
        effects.append(rid)
        return generate(*args, **kwargs)

    monkeypatch.setattr(EchoBackend, "generate", answer)
    first = claim_request(paths, pending)
    with ThreadPoolExecutor(max_workers=4) as pool:
        _drive(base, paths, first, GatewayRequestContinuations(pool))
    parked = read_json_file(pending)
    assert parked["deferred_reason"] == "GATEWAY_HISTORY_INDEX_PENDING" and not effects
    if resume:
        for key in ("runtime_authority", "active_turn_recovery", "conversation_claim"):
            assert parked[key] == handoff[key]
    assert not select_ready_requests(paths.inbox, now=clock).candidates
    if channel == "feishu" and not resume:
        # 丢掉旧进程的全部内存提示；新车道第一拍须先查到持久等待，再从普通积压前抢到修复片。
        monkeypatch.setattr(history, "_HISTORY_REPAIR_QUEUE", history._HistoryRepairQueue())
        sweep = _GatewayHistoryWaitSweep()
        dispatcher = object.__new__(_RequestDispatcher)
        dispatcher._history_wait = sweep
        dispatcher.bootstrap_agent = base
        dispatcher.paths = paths
        dispatcher._commit_background_segment = lambda operation, watermark: operation()
        for i in range(12):
            assert history._schedule_history_repair(store, f"background-{i}")
        observed = []
        maintain = history._catch_up_history_index

        def record(store, thread_id):
            observed.append(thread_id)
            return maintain(store, thread_id)

        monkeypatch.setattr(history, "_catch_up_history_index", record)
        dispatcher._history_repair_step()
        assert thread in observed and len(observed) <= history._HISTORY_REPAIR_PARALLELISM
    deadline = time.monotonic() + 8
    while history.history_repair_status(store, thread)["status"] != "ready":
        assert time.monotonic() < deadline
        if not history.maintain_gateway_history_repairs():
            time.sleep(0.01)
    sweep.step(paths, base)
    page = select_ready_requests(paths.inbox, now=clock)
    assert [path for path, _ in page.candidates] == [pending]
    assert parked["history_preparation_episode"]["status"] == "waiting"
    assert parked["not_before_at"] == 0 and parked.get("admission_wait_reason") != "retry_backoff"
    replacement = claim_request(paths, pending)
    assert replacement.request_id == rid and replacement.lease_epoch == first.lease_epoch + 1
    assert not claim_request(paths, pending)
    with ThreadPoolExecutor(max_workers=4) as pool:
        _drive(base, paths, replacement, GatewayRequestContinuations(pool))
    result = read_json_file(paths.terminal / pending.name)
    assert result["terminal_response"]["ok"] and effects == [rid]
    assert result["id"] == rid and result["conversation_claim"]["thread_id"] == thread
    assert request_worker._resolve_request_owner_identity(base, result) == owner
    notices = result["terminal_response"]["channel_delivery"].get("host_notices", [])
    assert sum("重启" in item.get("text", "") for item in notices) == int(resume)


def test_pre_execution_promotes_only_same_owner_and_preserves_repair_deadline(tmp_path, monkeypatch):
    first, demanded = [SimpleNamespace(storage=SimpleNamespace(root=tmp_path / owner)) for owner in ("a", "b")]
    for store in (first, demanded):
        assert history._schedule_history_repair(store, "same-thread")
    monkeypatch.setattr(history, "_verified_history_progress", lambda *args, **kwargs: (None, "history_state_unreadable"))
    history._repair_gateway_history(
        demanded, "same-thread", [], revision=(None, None), purpose=history.HistoryReadPurpose.PRE_EXECUTION,
    )
    queue = history._HISTORY_REPAIR_QUEUE
    due = time.monotonic()
    assert queue.take(1, due, set())[0][1] is demanded
    key = (str(demanded.storage.root), "same-thread")
    queue[key] = (demanded, 1, due + 10, "busy")
    history._repair_gateway_history(
        demanded, "same-thread", [], revision=(None, None), purpose=history.HistoryReadPurpose.PRE_EXECUTION,
    )
    assert queue.take(1, due, set())[0][1] is first
    assert not queue.take(1, due + 9, set())
    assert queue.take(1, due + 10, set())[0][1] is demanded


def test_repair_signals_cover_finish_race_dedup_and_isolation(tmp_path, monkeypatch):
    store = SimpleNamespace(storage=SimpleNamespace(root=tmp_path / "owner"))
    request = tmp_path / "gateway" / "pending" / "active.json"
    queue = history._HISTORY_REPAIR_QUEUE
    key = (str(store.storage.root), "thread")
    assert history._schedule_history_repair(store, "thread")

    def race(*args, **kwargs):
        # 返回旧快照前任务已结束，此时不存在能再次通知的作业。
        assert queue.take(1, time.monotonic(), set())[0][0] == key
        queue.completed(key)
        return {"status": "running", "error_code": ""}

    monkeypatch.setattr(history, "history_repair_status", race)
    history.register_waiting_history_repair(store, "thread", pending_path=request)
    monkeypatch.setattr(history, "history_repair_status", lambda *args, **kwargs: {"status": "ready", "error_code": ""})
    history.register_waiting_history_repair(store, "thread", pending_path=request)
    assert history.take_history_wait_signal(tmp_path / "another") is None
    assert history.take_history_wait_signal(request.parent) == (request, False)
    assert history.take_history_wait_signal(request.parent) is None
    assert not queue._demand and not queue._waiting and not queue._signals


def test_signal_rechecks_are_paged_even_with_busy_first_record(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts import io

    paths = SimpleNamespace(root=tmp_path, inbox=tmp_path / "pending")
    count = history.HISTORY_WAIT_SIGNAL_PAGE
    entries = [paths.inbox / f"q-{i}.json" for i in range(count + 1)]
    queue = history._HISTORY_REPAIR_QUEUE
    for entry in entries:
        queue.signal(entry)
    seen = []

    def busy(path, **kwargs):
        seen.append(path)
        return SimpleNamespace(lock_busy=path == entries[0], transient=False, load_error=True)

    monkeypatch.setattr(io, "read_json_snapshot", busy)
    sweep = _GatewayHistoryWaitSweep()
    sweep._next_at = time.monotonic() + 60
    sweep.step(paths, object())
    assert seen == entries[:-1] and sweep.more_signals
    sweep.step(paths, object())
    assert seen == entries + [entries[0]] and not sweep.more_signals
    assert not queue._signals


def test_parked_priority_follows_slices_but_never_runs_a_delayed_or_busy_key(tmp_path):
    queue = history._HISTORY_REPAIR_QUEUE
    store = SimpleNamespace(storage=SimpleNamespace(root=tmp_path))
    keys = [(str(tmp_path), i) for i in range(8)]
    for key in keys:
        queue[key] = store, 0, 0, ""
    for key in keys[3:]:
        queue.prioritize(key, tmp_path / f"{key[1]}.json")
    due = time.monotonic()
    batch = queue.take(4, due, {keys[3]})
    assert [row[0] for row in batch] == [keys[4], keys[5], keys[6], keys[0]]
    queue[keys[4]] = store, 1, due + 5, "busy"
    for key, _, _ in batch[1:]:
        queue.completed(key)
    assert [row[0] for row in queue.take(4, due, set())] == [keys[3], keys[7], keys[1], keys[2]]
    assert queue.next_due() == due + 5
    assert queue.take(1, due + 5, set())[0][0] == keys[4]
    for key in keys:
        queue.completed(key)
    assert not queue._demand and not queue._waiting
    signals = [history.take_history_wait_signal(tmp_path)[0].name for _ in keys[3:]]
    assert sorted(signals) == [f"{key[1]}.json" for key in keys[3:]]


@pytest.mark.parametrize("mode", ["two-ready", "async", "stale-generation", "rebound-owner", "already-claimed"])
def test_committed_wait_rejoins_partial_dispatch_page_without_skipping_ordinary_rows(
    tmp_path, monkeypatch, mode,
):
    from agent_py_agent.agent.gateway_parts.request_client import (
        GatewayAskParams,
        submit_gateway_ask,
    )
    from agent_py_agent.cli.models import GatewayRunContext

    base = _gateway(tmp_path)
    paths = gateway_paths(base)
    ensure_gateway_folders(paths)
    monkeypatch.setattr(request_worker, "admission", request_worker.GatewayAdmission())
    _install_echo(base, OwnerIdentity.local_main())
    waits = {}
    for channel in (["tui", "feishu"] if mode in ("two-ready", "async") else ["tui"]):
        rid, pending, _ = _ask(paths, base, channel, "有原文待补的合成回合")
        request = read_json_file(pending)
        if channel == "feishu":
            _install_echo(base, request_worker._resolve_request_owner_identity(base, request))
        agent = request_worker._resolve_request_agent(base, request)
        conversation = dict(request["conversation"], owner_id=agent.home_paths.owner_id)
        thread = agent.conversation_store.threads.get_or_create(conversation).thread_id
        request_history._queue_gateway_conversation_repair(
            agent, {}, SimpleNamespace(thread_id=thread), request_id="earlier-" + channel,
            role="assistant", content="旧合成回执",
        )
        with ThreadPoolExecutor(max_workers=4) as pool:
            _drive(base, paths, claim_request(paths, pending), GatewayRequestContinuations(pool))
        waits[pending] = read_json_file(pending)
        assert recovery.history_preparation_waiting(waits[pending]) and waits[pending]["id"] == rid

    user = base.home_paths.owner_id
    ordinary = [submit_gateway_ask(paths, params=GatewayAskParams(
        prompt="普通合成回合", chat_session_id=f"normal-{i}", canonical_user_id=user, channel_user_id=user,
    ))[0] for i in range(5)]
    host = _RequestDispatcher(GatewayRunContext(base, paths, tmp_path / "fixture.yaml"), paths)
    gate = host._scan_gate
    claims = gate.claims
    accepted = []

    def submit(claim, *args):
        accepted.append(claim.request_id)
        host._submit(claim, *args)

    def advance():
        request_worker.dispatch_pending_requests(paths, host.limits, submit, scan_gate=gate)

    try:
        # 先取真实就绪页，两个已停放的原件都不该在这一页。固定走池忙时的正式同步接手路径。
        claims._page.rows = request_worker._dispatch_page(paths, host.limits, gate, "")
        ordinary_order = [row[2].path.stem for row in claims._page.rows]
        assert sorted(ordinary_order) == sorted(ordinary)
        monkeypatch.setattr(claims, "_executor", SimpleNamespace(saturated=lambda: True))
        if mode != "async":
            monkeypatch.setattr(claims, "_ready_executor", SimpleNamespace(saturated=lambda: True))
        deadline = time.monotonic() + 15
        while any(recovery.history_preparation_waiting(read_json_file(p)) for p in waits):
            assert time.monotonic() < deadline
            history.maintain_gateway_history_repairs()
            host._history_wait.step(paths, base)
        for pending in waits:
            row = read_json_file(pending)
            assert row["history_preparation_episode"]["last_observation"]["status"] == "ready"
        if mode in ("stale-generation", "rebound-owner"):
            stale = dict(waits[pending])
            if mode == "stale-generation":
                stale["history_preparation_episode"] = dict(stale["history_preparation_episode"], wait_generation=0)
            else:
                stale["owner_id"] = "different-owner"
            if hasattr(claims, "note_history_ready"):
                claims.note_history_ready(pending, stale)
        if mode == "already-claimed":
            assert claim_request(paths, pending).request_id == pending.stem
        with monkeypatch.context() as full:
            full.setattr(claims, "_capacity", 0)
            advance()
            if mode == "async":
                assert claims._reading is not None and claims._reading.future is not None
                claims._reading.future.result(timeout=10)
                advance()
            assert not accepted
        with monkeypatch.context() as limited:
            limited.setattr(claims, "_reserved", claims._window)
            advance()
            assert not accepted
        while len(accepted) < (len(ordinary) + 2 if mode in ("two-ready", "async") else 1):
            assert time.monotonic() < deadline, accepted
            advance()
        if mode in ("two-ready", "async"):
            assert accepted[0] in {p.stem for p in waits}
            assert accepted[1] == ordinary_order[0]
            assert {accepted[0], accepted[2]} == {p.stem for p in waits}
            assert [rid for rid in accepted if rid in ordinary] == ordinary_order
            assert len(accepted) == len(set(accepted)) == len(ordinary) + len(waits)
        else:
            assert accepted[0] == ordinary_order[0]
    finally:
        host.shutdown()
        for pool in (host._ready_executor, host._executor, host._continuations._publish_executor):
            pool.shutdown(wait=True)
