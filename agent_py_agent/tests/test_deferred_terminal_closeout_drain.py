"""S1-3：延期终态收尾的耐久 due 账与恢复车道的定向结清。

2 s 收尾期限仍有效：期限内没结清就登记 due 并唤醒车道；全量恢复扫描节流未到期时，一个车道步内结清。原 worker 仍持有
收尾时不重复发布；失败项持久化下次重试时间，毒记录独立长退避且不占工作页；故障域上限只限制该域新增的 due 承诺。
"""
from __future__ import annotations

import errno
import json
import sqlite3
import threading
import time
from contextlib import ExitStack, closing
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import (
    GatewayAskParams,
    gateway_paths,
    recovery,
    request_worker,
    submit_gateway_ask,
    terminal_closeout_intent,
)
from agent_py_agent.agent.gateway_parts import terminal_closeout_due as due
from agent_py_agent.agent.gateway_parts.durable_commit import (
    TERMINAL_COMMIT_TOKEN,
    terminal_confirmation_path,
)
from agent_py_agent.agent.gateway_parts.io import (
    gateway_cleanup_deadline,
    read_json_file,
    write_gateway_request,
    write_json_file_atomic,
)
from agent_py_agent.agent.gateway_parts.queue_service import claim_request
from agent_py_agent.agent.gateway_parts.recovery import (
    _RecoveryContext,
    recover_deferred_terminal_closeouts,
)
from agent_py_agent.agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex
from agent_py_agent.agent.gateway_parts.request_owner_binding import (
    bind_request_owner,
    frozen_request_owner,
)
from agent_py_agent.agent.gateway_parts.request_worker import _finish_claimed_gateway_request
from agent_py_agent.agent.gateway_parts.terminal_closeout_intent import (
    read_terminal_closeout,
    retain_terminal_closeout,
    terminal_closeout_attempt,
)
from agent_py_agent.cli import gateway_loops
from agent_py_agent.cli.gateway_loops import LoopErrorBackoff
from agent_py_agent.tests.test_local_store_gateway_recovery import (
    _ensure_gateway_dirs,
    _make_recovery_agent,
)


def _claimed(tmp_path, count=1):
    agent = _make_recovery_agent(tmp_path)
    paths = gateway_paths(agent)
    _ensure_gateway_dirs(paths)
    claims = []
    for index in range(count):
        _request_id, inbox, _ = submit_gateway_ask(paths, params=GatewayAskParams(prompt=f"s13-due-{index}", save=False))
        claim = claim_request(paths, inbox)
        assert claim is not None
        claims.append(claim)
    return agent, paths, claims


def _response(request_id):
    return {"id": request_id, "ok": True, "status": "done", "response": "原终答"}


def _due_files(paths):
    return sorted((paths.root / "terminal_closeout_due").glob("*.json"))


def _context(agent):
    return _RecoveryContext(time.time(), 2, 900, False, agent, None)


def _retained(paths, claim):
    """留存原终答并登记 due，等同于 worker 收尾期限内未结清。"""
    request = read_json_file(claim.path)
    retain_terminal_closeout(paths, request, _response(claim.request_id))
    assert due.note_deferred_terminal_closeout(paths, request) == "noted"
    return request


@pytest.fixture
def clock(monkeypatch):
    """due 账用墙钟持久化下次重试时间；这里只把它的时钟往前拨。"""
    state = {"offset": 0.0}
    real = time.time
    monkeypatch.setattr(due, "time", SimpleNamespace(time=lambda: real() + state["offset"],
                                                     monotonic=time.monotonic))
    return state


@pytest.fixture(autouse=True)
def _fresh_indexes():
    due._INDEXES.clear()
    yield
    due._INDEXES.clear()


def _stub_dispatcher(agent, paths):
    dispatcher = object.__new__(gateway_loops._RequestDispatcher)
    dispatcher.paths = paths
    dispatcher.bootstrap_agent = agent
    dispatcher._admission_gate = None
    dispatcher._recovery_backoff = LoopErrorBackoff()
    full_scans = []
    # 全量恢复扫描节流尚未到期：本步只能靠 due 账结清。
    dispatcher._recover_throttle = SimpleNamespace(due=lambda: False, remaining=lambda: 300.0,
                                                   defer=lambda seconds: None)
    dispatcher._recover_once = lambda: full_scans.append(1)
    return dispatcher, full_scans


def test_deadline_still_bounds_the_closeout_and_one_lane_step_settles_it(tmp_path):
    from agent_py_agent.agent.user_space import kept_files

    # 验证旧松散布局下 RecoveryPendingIndex.path 占锁时 2 s 收尾期限仍退让给 due 账。
    with kept_files.writable_process_scope(False):
        agent, paths, (claim,) = _claimed(tmp_path)
        request = read_json_file(claim.path)
        woken = threading.Event()
        unregister = due.register_deferred_closeout_waker(paths, woken.set)
        index = RecoveryPendingIndex(paths.root)
        index.refresh("terminal", paths.terminal)
        try:
            with closing(sqlite3.connect(index.path)) as lock:
                lock.execute("BEGIN IMMEDIATE")
                started = time.monotonic()
                _finish_claimed_gateway_request(
                    paths, claim.path, claim.request_id, _response(claim.request_id),
                    expected_execution_attempt_id=claim.execution_attempt_id, expected_lease_epoch=claim.lease_epoch,
                )
                elapsed = time.monotonic() - started
                lock.rollback()
        finally:
            unregister()
        # 2 s 收尾期限仍是上界：期限到就返回，结果留给 due 账。
        assert elapsed < 4.0
        assert claim.path.exists() and read_terminal_closeout(paths, request) is not None
        assert len(_due_files(paths)) == 1 and woken.is_set()

        dispatcher, full_scans = _stub_dispatcher(agent, paths)
        assert dispatcher._recovery_lane_step() == 300.0
        assert full_scans == []
        canonical = read_json_file(paths.terminal / claim.path.name)
        assert canonical["terminal_response"] == _response(claim.request_id) and canonical[TERMINAL_COMMIT_TOKEN]
        assert not claim.path.exists() and read_terminal_closeout(paths, request) is None
        assert _due_files(paths) == []



@pytest.mark.parametrize("startup", [False, True], ids=["maintenance", "startup"])
def test_scan_budget_hands_off_a_verified_intent_to_the_durable_lane(tmp_path, monkeypatch, startup):
    from agent_py_agent.agent.gateway_parts import terminal_closeout_intent

    agent, paths, (claim,) = _claimed(tmp_path)
    request = read_json_file(claim.path)
    response = _response(claim.request_id)
    terminal_closeout_intent.retain_terminal_closeout(paths, request, response)
    real_read = terminal_closeout_intent.read_terminal_closeout
    real_monotonic = time.monotonic
    now = real_monotonic()
    deadline = now + 0.075

    def read_intent(*args, **kwargs):
        nonlocal now
        intent = real_read(*args, **kwargs)
        if intent is not None and gateway_cleanup_deadline() == deadline:
            # 正常完成原意图读取与摘要校验，但耗尽本次扫描片。
            now = deadline
        return intent

    with monkeypatch.context() as patch:
        patch.setattr(time, "monotonic", lambda: now)
        patch.setattr(terminal_closeout_intent, "read_terminal_closeout", read_intent)
        context = replace(_context(agent), startup=startup, wait_for_terminal_turn=False)
        scan_retries = []
        report = recovery._recover_processing_paths(
            paths, [claim.path], context, deadline=deadline, retry=scan_retries.append if startup else None,
        )
    assert report.summary["requeued"] == report.summary["failed"] == report.summary["archived"] == 0
    assert claim.path.exists() and not (paths.inbox / claim.path.name).exists()
    assert not (paths.terminal / claim.path.name).exists()
    (record_path,) = _due_files(paths)
    record = json.loads(record_path.read_text())
    assert (record["request_id"], record["execution_attempt_id"]) == (claim.request_id, claim.execution_attempt_id)
    assert scan_retries == []
    # 模拟重新启动后从磁盘恢复定向记录，并交付原终答。
    due._INDEXES.clear()
    assert recover_deferred_terminal_closeouts(paths, _context(agent)) is None
    canonical = read_json_file(paths.terminal / claim.path.name)
    assert canonical["terminal_response"] == response and canonical[TERMINAL_COMMIT_TOKEN]
    assert not claim.path.exists() and not (paths.inbox / claim.path.name).exists()
    assert _due_files(paths) == [] and read_terminal_closeout(paths, request) is None


@pytest.mark.parametrize("terminal_source", ["hot-canonical", "closed-processing"])
@pytest.mark.parametrize("channel", ["local", "feishu"])
def test_startup_budget_hands_off_a_verified_terminal(tmp_path, monkeypatch, terminal_source, channel):
    agent = _make_recovery_agent(tmp_path)
    agent.config.gateway_per_user_owner_scoping = True
    paths = gateway_paths(agent)
    _ensure_gateway_dirs(paths)
    user = "local-agent" if channel == "local" else "ou_closeout_user"
    payload = bind_request_owner(agent, {
        "id": "closeout-request", "kind": "ask", "prompt": "恢复原终答", "save": False,
        "status": "pending", "created_at": time.time(), "user_id": user,
        "metadata": {"channel": channel, "channel_chat_type": "p2p", "channel_chat_id": "closeout-session"},
        "conversation": {"channel": channel, "canonical_user_id": user, "channel_conversation_id": "closeout-session"},
    })
    inbox = write_gateway_request(paths, payload)
    claim = claim_request(paths, inbox)
    assert claim is not None
    request = read_json_file(claim.path)
    owner = frozen_request_owner(request)
    assert (owner.provider, owner.owner_kind, owner.owner_id) == (
        ("local", "main", "main") if channel == "local" else ("feishu", "user", user)
    )
    response = _response(claim.request_id)
    closed = recovery._terminal_gateway_request_payload(claim.request_id, request, response)
    canonical = paths.terminal / claim.path.name
    source = claim.path
    if terminal_source == "hot-canonical":
        source = canonical
        closed[TERMINAL_COMMIT_TOKEN] = closed["terminal_segment_generation"] = "a" * 32
    write_json_file_atomic(source, closed, durability="terminal")
    assert read_terminal_closeout(paths, request) is None
    source_before = source.read_bytes()
    processing_before = claim.path.read_bytes()

    now = time.monotonic()
    deadline = now + 0.075
    validate_chunk = recovery._validated_terminal_chunk_target

    def validate_and_expire(*args, **kwargs):
        nonlocal now
        result = validate_chunk(*args, **kwargs)
        if gateway_cleanup_deadline() == deadline:
            now = deadline
        return result

    scan_retries = []
    with monkeypatch.context() as patch:
        patch.setattr(time, "monotonic", lambda: now)
        patch.setattr(recovery, "_validated_terminal_chunk_target", validate_and_expire)
        report = recovery._recover_processing_paths(
            paths, [claim.path], replace(_context(agent), startup=True, wait_for_terminal_turn=False),
            deadline=deadline, retry=scan_retries.append,
        )
    assert now == deadline
    assert report.summary == {"checked": 1, "requeued": 0, "failed": 0, "archived": 0, "projected": 0}
    assert report.load_errors == []
    assert scan_retries == []
    assert source.read_bytes() == source_before and claim.path.read_bytes() == processing_before
    assert not terminal_confirmation_path(canonical).exists()
    assert not inbox.exists()
    (record_path,) = _due_files(paths)
    record = json.loads(record_path.read_text())
    assert (record["request_id"], record["execution_attempt_id"]) == (claim.request_id, claim.execution_attempt_id)
    assert record["domain"] == request["owner_id"]

    due._INDEXES.clear()
    assert recover_deferred_terminal_closeouts(paths, _context(agent)) is None
    terminal = read_json_file(canonical)
    assert terminal["terminal_response"] == response and terminal[TERMINAL_COMMIT_TOKEN]
    confirmation = read_json_file(terminal_confirmation_path(canonical))
    assert confirmation[TERMINAL_COMMIT_TOKEN] == terminal[TERMINAL_COMMIT_TOKEN]
    for field in ("execution_attempt_id", "lease_epoch", "conversation", "request_fingerprint"):
        assert terminal[field] == closed[field]
    assert frozen_request_owner(terminal) == owner
    if terminal_source == "hot-canonical":
        assert canonical.read_bytes() == source_before
    assert not claim.path.exists() and not inbox.exists() and _due_files(paths) == []


def test_drain_while_the_original_worker_holds_the_closeout_settles_on_a_later_step(tmp_path, clock):
    agent, paths, (claim,) = _claimed(tmp_path)
    _retained(paths, claim)
    with terminal_closeout_attempt(paths, claim.request_id, claim.execution_attempt_id) as acquired:
        assert acquired
        wait = recover_deferred_terminal_closeouts(paths, _context(agent))
    assert claim.path.exists() and not (paths.terminal / claim.path.name).exists()
    (record_path,) = _due_files(paths)
    record = json.loads(record_path.read_text())
    assert (record["failures"], record["last_outcome"], record["poison"]) == (1, "busy", False)
    assert wait is not None and 0 < wait <= due._DUE_RETRY_BASE_SECONDS
    # 未到下次重试时间不重试。
    assert recover_deferred_terminal_closeouts(paths, _context(agent)) is not None and claim.path.exists()
    clock["offset"] = due._DUE_RETRY_BASE_SECONDS + 0.1
    assert recover_deferred_terminal_closeouts(paths, _context(agent)) is None
    canonical = read_json_file(paths.terminal / claim.path.name)
    token = canonical[TERMINAL_COMMIT_TOKEN]
    assert not claim.path.exists() and _due_files(paths) == []
    # 终态只写一次：之后的恢复不再改写。
    assert recovery.recover_gateway_processing_requests(paths, agent=agent)["archived"] == 0
    assert read_json_file(paths.terminal / claim.path.name)[TERMINAL_COMMIT_TOKEN] == token


def test_failures_persist_the_next_retry_and_a_poison_record_does_not_block_others(tmp_path, clock, monkeypatch):
    agent, paths, (bad, good) = _claimed(tmp_path, 2)
    _retained(paths, bad)
    real = recovery._recover_one_processing_request

    def failing(paths_, request_path, context, report):
        if request_path.stem == bad.request_id:
            raise OSError("fixture: closeout storage failure")
        return real(paths_, request_path, context, report)

    monkeypatch.setattr(recovery, "_recover_one_processing_request", failing)
    delays = []
    for attempt in range(1, due._DUE_POISON_ATTEMPT_COUNT + 1):
        before = due.time.time()
        recover_deferred_terminal_closeouts(paths, _context(agent))
        (record_path,) = _due_files(paths)
        record = json.loads(record_path.read_text())
        assert (record["failures"], record["last_outcome"]) == (attempt, "OSError")
        delays.append(round(record["next_retry_at"] - before))
        clock["offset"] = record["next_retry_at"] - time.time() + 0.01
    assert delays == [1, 2, 4, 8, 16, round(due._DUE_POISON_RETRY_SECONDS)]
    assert record["poison"] is True and bad.path.exists()
    watermark = due.closeout_watermark()
    assert (watermark["due_records"], watermark["poison_records"]) == (1, 1)
    assert watermark["oldest_deferred_seconds"] > 0 and watermark["counts"]["drain_poisoned"] >= 1
    # 毒记录退避期间，另一个 owner 新登记的延期照常在下一步结清。
    _retained(paths, good)
    recover_deferred_terminal_closeouts(paths, _context(agent))
    assert not good.path.exists() and (paths.terminal / good.path.name).is_file()
    assert len(_due_files(paths)) == 1 and bad.path.exists()


def test_a_full_domain_refuses_only_its_own_new_due_commitments(tmp_path, monkeypatch):
    _agent, paths, claims = _claimed(tmp_path, 3)
    monkeypatch.setattr(due, "_DUE_DOMAIN_LIMIT_RECORDS", 2)
    payloads = [read_json_file(claim.path) for claim in claims]
    for payload in payloads:
        payload["owner_id"] = "providers/feishu/users/ou_failing"
    assert [due.note_deferred_terminal_closeout(paths, payload) for payload in payloads] == [
        "noted", "noted", "domain_capped"]
    assert due.note_deferred_terminal_closeout(paths, payloads[0]) == "present"
    healthy = dict(payloads[2], owner_id="providers/feishu/users/ou_healthy")
    assert due.note_deferred_terminal_closeout(paths, healthy) == "noted"
    monkeypatch.setattr(due, "_DUE_TOTAL_LIMIT_RECORDS", 3)
    other = dict(payloads[2], owner_id="providers/feishu/users/ou_third")
    assert due.note_deferred_terminal_closeout(paths, other) == "total_capped"
    assert len(_due_files(paths)) == 3


def test_the_work_page_is_bounded_and_ordered_by_due_time(tmp_path, monkeypatch):
    _agent, paths, claims = _claimed(tmp_path, 5)
    for claim in claims:
        assert due.note_deferred_terminal_closeout(paths, read_json_file(claim.path)) == "noted"
    monkeypatch.setattr(due, "_DUE_PAGE_RECORDS", 2)
    page, wait = due.due_terminal_closeouts(paths, now=time.time() + 1)
    assert len(page) == 2 and wait == 0.0
    records = {path.name: json.loads(path.read_text()) for path in _due_files(paths)}
    expected = sorted(records, key=lambda name: (records[name]["next_retry_at"], name))[:2]
    assert [entry.name for entry in page] == expected


def test_moot_and_unreadable_due_records_are_settled(tmp_path):
    agent, paths, (gone, rearmed, unretained) = _claimed(tmp_path, 3)
    for claim in (gone, rearmed, unretained):
        assert due.note_deferred_terminal_closeout(paths, read_json_file(claim.path)) == "noted"
    gone.path.unlink()
    payload = read_json_file(rearmed.path)
    payload["execution_attempt_id"] = "a-newer-attempt"
    rearmed.path.write_text(json.dumps(payload))
    broken = paths.root / "terminal_closeout_due" / ("0" * 16 + "-" + "f" * 64 + ".json")
    broken.write_text("{not json")
    assert recover_deferred_terminal_closeouts(paths, _context(agent)) is None
    assert _due_files(paths) == []
    # 旧提示只删 due，不动请求本身。
    assert rearmed.path.exists() and unretained.path.exists()


def test_a_deferral_wakes_the_recovery_lane_before_the_full_scan_is_due(tmp_path, monkeypatch):
    agent, paths, (claim,) = _claimed(tmp_path)
    dispatcher, full_scans = _stub_dispatcher(agent, paths)
    dispatcher._scan_gate = gateway_loops.GatewayInboxScanGate()
    for step in ("_closing_lane_step", "_retention_lane_step", "_projection_lane_step", "_reconcile_lane_step",
                 "_history_repair_lane_step"):
        monkeypatch.setattr(dispatcher, step, lambda: 600.0)
    monkeypatch.setattr(dispatcher, "_ready_index_lane_step", lambda names: 600.0)
    lanes = gateway_loops._DispatcherMaintenanceLanes(dispatcher)
    lanes.start()
    try:
        # 车道已按全量节流睡下（300 s）；登记一条延期必须立即把它叫醒。
        deadline = time.monotonic() + 5
        while due._root_key(paths) not in due._WAKERS:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        time.sleep(0.3)
        _retained(paths, claim)
        deadline = time.monotonic() + 5
        while claim.path.exists():
            assert time.monotonic() < deadline, "登记延期后恢复车道没有被唤醒"
            time.sleep(0.02)
    finally:
        lanes.stop(5)
    assert (paths.terminal / claim.path.name).is_file() and _due_files(paths) == []
    assert full_scans == []
    assert due._root_key(paths) not in due._WAKERS


def _unreadable_once(monkeypatch, request_path, *, lock_busy, unlink=False):
    """把下一次对该记录的读取换成读失败（可选同时把文件挪走，模拟读的同时被归档）；之后恢复真实读取。"""
    from agent_py_agent.agent.gateway_parts.io import GatewayJsonReadReport

    real = recovery.read_json_file_report
    calls = []

    def reader(path, **kwargs):
        if path == request_path and not calls:
            calls.append(path)
            if unlink:
                path.unlink()
            return GatewayJsonReadReport({}, {"error_type": "BlockingIOError" if lock_busy else "OSError",
                                              "message": "fixture: unreadable once"}, lock_busy=lock_busy)
        return real(path, **kwargs)

    monkeypatch.setattr(recovery, "read_json_file_report", reader)
    return calls


@pytest.mark.parametrize("lock_busy", [True, False], ids=["lock_busy", "transient_oserror"])
def test_an_unreadable_drain_read_never_fails_a_live_successor_attempt(tmp_path, clock, monkeypatch, lock_busy):
    # Neon P1-4：读不出时核不了 attempt，定向收尾只推迟；绝不走无 attempt 围栏的失败收口去改写后继执行轮。
    agent, paths, (claim,) = _claimed(tmp_path)
    assert due.note_deferred_terminal_closeout(paths, read_json_file(claim.path)) == "noted"
    successor = read_json_file(claim.path)
    successor["execution_attempt_id"] = "a-live-successor-attempt"
    claim.path.write_text(json.dumps(successor))
    calls = _unreadable_once(monkeypatch, claim.path, lock_busy=lock_busy)
    assert recover_deferred_terminal_closeouts(paths, _context(agent)) is not None
    assert calls == [claim.path]
    assert read_json_file(claim.path) == successor
    assert not (paths.failed / claim.path.name).exists() and not (paths.terminal / claim.path.name).exists()
    (record_path,) = _due_files(paths)
    assert json.loads(record_path.read_text())["failures"] == 1
    # 下次重试读得出：旧 attempt 的提示只删 due，后继执行轮原样不动。
    clock["offset"] = due._DUE_RETRY_BASE_SECONDS + 0.1
    assert recover_deferred_terminal_closeouts(paths, _context(agent)) is None
    assert _due_files(paths) == [] and read_json_file(claim.path) == successor


def test_a_record_archived_during_the_drain_read_settles_without_corruption(tmp_path, monkeypatch):
    agent, paths, (claim,) = _claimed(tmp_path)
    assert due.note_deferred_terminal_closeout(paths, read_json_file(claim.path)) == "noted"
    errors = []
    monkeypatch.setattr(recovery, "_report_gateway_side_effect_error", lambda *args: errors.append(args))
    _unreadable_once(monkeypatch, claim.path, lock_busy=False, unlink=True)
    assert recover_deferred_terminal_closeouts(paths, _context(agent)) is None
    assert _due_files(paths) == [] and errors == []
    assert not (paths.failed / claim.path.name).exists()


def test_the_full_scan_leaves_a_lock_busy_or_vanished_record_for_the_next_pass(tmp_path, monkeypatch):
    agent, paths, (busy, vanished) = _claimed(tmp_path, 2)
    before = read_json_file(busy.path)
    _unreadable_once(monkeypatch, busy.path, lock_busy=True)
    summary = recovery.recover_gateway_processing_requests(paths, agent=agent)
    assert summary["failed"] == 0 and read_json_file(busy.path) == before
    assert not (paths.failed / busy.path.name).exists()
    _unreadable_once(monkeypatch, vanished.path, lock_busy=False, unlink=True)
    summary = recovery.recover_gateway_processing_requests(paths, agent=agent)
    assert summary["failed"] == 0 and not (paths.failed / vanished.path.name).exists()


@pytest.mark.parametrize("cause", ["budget_expired", "held_by_worker"])
def test_transient_contention_backs_off_but_never_poisons(tmp_path, clock, monkeypatch, cause):
    # 12-20 53 窗口压测：GC 全停顿 6–17 s 让 2 s 收尾预算连续过期，6 次后转毒按 600 s 重试，已生成的回答 24–29 分钟没显示。
    #   瞬时争用只退避到 _DUE_RETRY_MAX_SECONDS，不转毒；争用消失的下一步就结清。
    agent, paths, (claim,) = _claimed(tmp_path)
    _retained(paths, claim)
    real = recovery._recover_one_processing_request

    def expired(paths_, request_path, context, report):
        raise BlockingIOError("local IO resource budget expired")

    attempts = due._DUE_POISON_ATTEMPT_COUNT + 3
    delays = []
    with ExitStack() as held:
        if cause == "held_by_worker":
            assert held.enter_context(terminal_closeout_attempt(paths, claim.request_id, claim.execution_attempt_id))
        else:
            monkeypatch.setattr(recovery, "_recover_one_processing_request", expired)
        for attempt in range(1, attempts + 1):
            before = due.time.time()
            recover_deferred_terminal_closeouts(paths, _context(agent))
            (record_path,) = _due_files(paths)
            record = json.loads(record_path.read_text())
            assert record["failures"] == attempt and record["poison"] is False
            delays.append(round(record["next_retry_at"] - before))
            clock["offset"] = record["next_retry_at"] - time.time() + 0.01
    assert delays == [min(round(due._DUE_RETRY_MAX_SECONDS), 2 ** n) for n in range(attempts)]
    assert due.closeout_watermark()["poison_records"] == 0
    monkeypatch.setattr(recovery, "_recover_one_processing_request", real)
    assert recover_deferred_terminal_closeouts(paths, _context(agent)) is None
    assert not claim.path.exists() and (paths.terminal / claim.path.name).is_file() and _due_files(paths) == []


def test_cap_logged_releases_after_capped_domains_clear(tmp_path, monkeypatch, caplog):
    # 087：N 个不同 owner 域依次触顶并清空待结清项后，_CAP_LOGGED 不残留历史域条目；
    #   域未清空时仍保持 60 秒告警节流，total_capped 在整账清空后也一并释放。
    domain_count = 5
    agent, paths, claims = _claimed(tmp_path, domain_count * 2 + 2)
    root = due._root_key(paths)
    monkeypatch.setattr(due, "_DUE_DOMAIN_LIMIT_RECORDS", 1)

    for index in range(domain_count):
        owner = f"providers/feishu/users/ou_cap_hist_{index}"
        first = dict(read_json_file(claims[index * 2].path), owner_id=owner)
        second = dict(read_json_file(claims[index * 2 + 1].path), owner_id=owner)
        assert due.note_deferred_terminal_closeout(paths, first) == "noted"
        assert due.note_deferred_terminal_closeout(paths, second) == "domain_capped"
        assert (root, owner) in due._CAP_LOGGED
        assert recover_deferred_terminal_closeouts(paths, _context(agent)) is None
        assert _due_files(paths) == []

    assert [key for key in due._CAP_LOGGED if key[0] == root] == []

    # 域内仍有待结清项时，重复触顶保持原 60 秒节流；总账触顶并在清空后也释放。
    monkeypatch.setattr(due, "_DUE_DOMAIN_LIMIT_RECORDS", 2)
    monkeypatch.setattr(due, "_DUE_TOTAL_LIMIT_RECORDS", 2)
    owner_a = "providers/feishu/users/ou_cap_throttle"
    owner_b = "providers/feishu/users/ou_cap_total"
    tail = [read_json_file(claim.path) for claim in claims[-4:]]
    caplog.clear()
    with caplog.at_level("WARNING", logger=due.logger.name):
        assert due.note_deferred_terminal_closeout(paths, dict(tail[0], owner_id=owner_a)) == "noted"
        assert due.note_deferred_terminal_closeout(paths, dict(tail[1], owner_id=owner_a)) == "noted"
        assert due.note_deferred_terminal_closeout(paths, dict(tail[2], owner_id=owner_a)) == "domain_capped"
        assert due.note_deferred_terminal_closeout(paths, dict(tail[3], owner_id=owner_a)) == "domain_capped"
        assert due.note_deferred_terminal_closeout(paths, dict(tail[3], owner_id=owner_b)) == "total_capped"
    cap_warnings = [rec.message for rec in caplog.records if "GATEWAY_TERMINAL_CLOSEOUT_DUE_CAPPED" in rec.message]
    assert len(cap_warnings) == 2
    assert (root, owner_a) in due._CAP_LOGGED and (root, "") in due._CAP_LOGGED

    assert recover_deferred_terminal_closeouts(paths, _context(agent)) is None
    assert _due_files(paths) == []
    assert [key for key in due._CAP_LOGGED if key[0] == root] == []


def test_a_result_that_did_not_fit_on_the_disk_is_published_once_there_is_space(tmp_path, clock, monkeypatch):
    """12-22 实测：磁盘满 60 秒后空间恢复，写不进去的终答全部丢失，请求十几分钟停在处理中。"""
    agent, paths, (claim,) = _claimed(tmp_path)
    disk = {"full": True}

    def refuse_while_full(module, name):
        real = getattr(module, name)

        def write(*args, **kwargs):
            if disk["full"]:
                full = OSError(errno.ENOSPC, "No space left on device")
                if name == "_recover_terminal_closeout":
                    raise RuntimeError("无法建立 owner 隔离 agent") from full  # 第一次来的人：用户目录也建不起来
                raise full
            return real(*args, **kwargs)

        monkeypatch.setattr(module, name, write)

    refuse_while_full(terminal_closeout_intent, "_write_complete_intent")
    refuse_while_full(terminal_closeout_intent, "_publish_once_kept")
    refuse_while_full(due, "write_private_json_file_atomic_unlocked")
    refuse_while_full(recovery, "_recover_terminal_closeout")
    with pytest.raises(request_worker._TerminalCloseoutIntentUnavailable):
        _finish_claimed_gateway_request(
            paths, claim.path, claim.request_id, _response(claim.request_id),
            expected_execution_attempt_id=claim.execution_attempt_id, expected_lease_epoch=claim.lease_epoch,
        )
    for _ in range(due._DUE_POISON_ATTEMPT_COUNT + 3):
        wait = recover_deferred_terminal_closeouts(paths, _context(agent))
        assert wait is not None and wait <= due._DUE_RETRY_MAX_SECONDS, "磁盘满不是坏记录，不能拖到十分钟后"
        clock["offset"] += wait + 0.01
    assert claim.path.exists() and _due_files(paths) == []
    disk["full"] = False
    assert recover_deferred_terminal_closeouts(paths, _context(agent)) is None
    assert read_json_file(paths.terminal / claim.path.name)["terminal_response"] == _response(claim.request_id)
    assert not claim.path.exists() and terminal_closeout_intent._UNWRITTEN == {}
