"""只使用隔离的会话、调度账和执行树；合成时钟下不启动实际 worker。"""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.conversation import runtime, task_resources
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.conversation.task_run_closeout import settle_terminal_task_run
from agent_py_agent.agent.io import readonly_sqlite
from agent_py_agent.agent.runtime_db import schema
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.scheduler import dispatch
from agent_py_agent.agent.scheduler import repository as ledger
from agent_py_agent.agent.scheduler.dispatch import SchedulerTickPage
from agent_py_agent.agent.scheduler.service import SchedulerService
from agent_py_agent.tests.test_scheduler_service import _create


@pytest.fixture(autouse=True)
def projection_clock(monkeypatch):
    # 调度拍的 now 不控制 SQLite。只在本次退出取证内共用模拟时钟，保留真实开库、查询与读后核验。
    clock = SimpleNamespace(**vars(time))
    clock.now = 20.0
    clock.monotonic = lambda: clock.now
    read = task_resources._attempts_exited

    def read_snapshot(runtime, task_id):
        with monkeypatch.context() as scope:
            for module in (task_resources, readonly_sqlite, json_io, schema):
                scope.setattr(module, "time", clock)
            return read(runtime, task_id)

    monkeypatch.setattr(task_resources, "_attempts_exited", read_snapshot)
    return clock


@pytest.fixture(params=["local", "feishu"])
def case(request, tmp_path, monkeypatch):
    local = request.param == "local"
    owner = "local/main" if local else "ou_example"
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.get_or_create({
        "canonical_user_id": owner, "channel": "tui" if local else "feishu",
        "channel_conversation_id": "test", "channel_user_id": owner, "now": 900,
    })
    repo = ledger.SchedulerRepository(
        tmp_path / "scheduler", owner_provider=request.param,
        owner_kind="main" if local else "user", owner_id=owner,
    )
    job = _create(repo, thread.thread_id, name="定时检查")
    db = RuntimeRepository(tmp_path / "runtime.db")
    service = SchedulerService(
        repo, conversation_store=store,
        task_run_closeout=lambda key: settle_terminal_task_run(db, store, task_id=key),
    )
    # 与组合根一样接入本 owner 的执行账及进程目录，空目录和缺失权威是两个不同条件。
    from agent_py_agent.agent.scheduler.active_run_closeout import RoundSupervision

    service.round_supervision = RoundSupervision(SimpleNamespace(
        conversation_store=store, subagents=SimpleNamespace(runtime_db=db),
        home_paths=SimpleNamespace(owner_home_dir=tmp_path), subagent_runs_for_request=lambda *_a, **_kw: [],
    ))
    monkeypatch.setattr(ledger, "_runner_liveness", lambda _run: "alive")
    service.enqueue_ready_runs(now=1000)
    signal, = store.wakes.pending()
    return SimpleNamespace(store=store, repo=repo, service=service, db=db, signal=signal,
                           key=signal.root_task_id, job=job["job_id"], thread=thread.thread_id)


def _claim(c):
    result = c.service.claim_wake(c.signal, lease_seconds=10, now=1001)
    assert result.status == "claimed"
    return result.claim


def _sweep(c, mode, now):
    if mode == "direct":
        c.service.enqueue_ready_runs(now=now)
    else:
        page = SchedulerTickPage(time.monotonic() + 10, 8)
        dispatch._reconcile_waiting_page(c.service, page, retries={}, now=now)


def _closed(c, expected):
    assert c.repo.get_active_run(c.key) is None
    rows, errors = c.repo.history(job_id=c.job)
    assert not errors
    row, = [r for r in rows if r["run_id"] == c.key]
    assert row["status"] == expected
    return row


def _redispatched(c, mode, now, first):
    # 证明未开工：续租到期即沿原信封交回一次，不等看门狗；下次领取换新 epoch，任务与车道不动。
    _sweep(c, mode, now)
    row = c.repo.get_active_run(c.key)
    assert row["status"] == "queued" and row["start_redispatched_at"] == now and not row["claim_id"]
    assert c.store.tasks.load(c.key).status == "active" and c.repo.history() == ([], [])
    again = c.service.claim_wake(c.signal, lease_seconds=10, now=now + 1)
    assert again.status == "claimed" and again.claim.claim_id != first.claim_id
    assert c.repo.get_active_run(c.key)["claim_epoch"] == first.run["claim_epoch"] + 1
    return again.claim


@pytest.mark.parametrize("mode", ["direct", "page"])
@pytest.mark.parametrize("dropped", [False, True])
def test_claim_without_start_cannot_pin_a_lane_after_lost_worker(case, mode, dropped):
    c = case
    claim = _claim(c)
    if dropped:
        # 原信封已结束：没有可交回的信封，到期直接如实结清。
        c.store.wakes.mark_handled(c.signal.wake_signal_id, now=1002)
    _sweep(c, mode, 1010)
    assert c.repo.get_active_run(c.key)["claim_id"] == claim.claim_id
    now = 1012
    if not dropped:
        claim = _redispatched(c, mode, now, claim)
        _sweep(c, mode, now + 10)
        assert c.repo.get_active_run(c.key)["claim_id"] == claim.claim_id
        now += 12
    _sweep(c, mode, now)
    _sweep(c, mode, now + 1)
    row = _closed(c, "failed")
    assert row["error_code"] == "SCHEDULER_START_TIMEOUT"
    assert row["started_at"] == 0 and row["reexecutable"] is False
    assert c.store.tasks.load(c.key).status == "cancelled"
    notice, = c.repo.get_job(c.job)["attention"]["notices"]
    assert "未开工" in notice["text"] and "/schedule" not in notice["text"]
    assert c.service.claim_wake(c.signal, now=now + 2).status == "stale"
    assert c.repo.reserve_manual_run(c.job, now=now + 3)["run_id"] != c.key


def test_heartbeat_start_failure_returns_the_same_wake_once(case, monkeypatch):
    c = case
    scheduler = SimpleNamespace(store=c.store, scheduler_service=c.service, claim_ttl_seconds=10)
    monkeypatch.setattr(runtime, "_EXPLICIT_BACKGROUND_CLOCK", SimpleNamespace(get=lambda: True))

    def fail():
        raise RuntimeError("simulated start failure")

    monkeypatch.setattr(c.service, "heartbeat", lambda *a, **kw: SimpleNamespace(start=fail))
    for now in (1001, 1002):
        with pytest.raises(RuntimeError, match="simulated start failure"):
            runtime._claim_scheduler_wake(scheduler, c.signal, now=now)
        if now == 1001:
            row = c.repo.get_active_run(c.key)
            assert row["status"] == "queued" and not row["claim_id"]
            assert row["wake_signal_id"] == c.signal.wake_signal_id
    assert _closed(c, "failed")["error_code"] == "SCHEDULER_HEARTBEAT_START_FAILED"


@pytest.mark.parametrize("writer", ["release_unstarted_claim", "finish_run"])
@pytest.mark.parametrize("interleave", ["start", "renew", "replace"])
def test_start_or_new_claim_wins_before_settlement(case, monkeypatch, interleave, writer):
    c = case
    claim = _claim(c)
    now = 1012
    if writer == "finish_run":
        # 重派后再次到期才结清；交回与结清两个写入口都按原整行失配让给开工、续租或新领取。
        claim = _redispatched(c, "page", now, claim)
        now += 12
    original = getattr(c.repo, writer)
    changed = []

    def concurrent(*args, **kwargs):
        if interleave == "start":
            c.repo.mark_run_running(c.key, claim.claim_id, now=now)
        elif interleave == "renew":
            assert c.repo.heartbeat_run(c.key, claim.claim_id, lease_seconds=100, now=now)
        else:
            assert c.service.release(claim, now=now)
            # 在调度写入口换代，不在已持任务门时递归进入会话绑定。
            assert c.repo.claim_run(c.key, now=now, lease_seconds=30, wake_signal_id=c.signal.wake_signal_id)
        changed.append(c.repo.get_active_run(c.key))
        return original(*args, **kwargs)

    monkeypatch.setattr(c.repo, writer, concurrent)
    _sweep(c, "page", now)
    assert changed == [c.repo.get_active_run(c.key)]
    assert c.store.tasks.load(c.key).status == "active" and c.repo.history() == ([], [])


@pytest.mark.parametrize("protection", ["started", "renewed", "lane", "damaged", "unknown"])
def test_no_takeover_of_alive_or_unprovable_execution(case, monkeypatch, protection):
    c = case
    claim = _claim(c)
    if protection == "started":
        c.repo.mark_run_running(c.key, claim.claim_id, now=1002)
        # started_at 仅说明历史上开过工；另保留运行中的执行轮，才是当前执行的反证。
        c.db.record_run_creation(owner_id=c.repo.owner["id"], conversation_task_id=c.key,
                                 thread_id=c.thread, run_id=c.key, role="main")
        assert c.service.release(claim, now=1003)
        c.service.claim_wake(c.signal, lease_seconds=10, now=1004)
    elif protection == "renewed":
        assert c.repo.heartbeat_run(c.key, claim.claim_id, lease_seconds=100, now=1003)
    elif protection == "lane":
        assert c.store.claims.acquire({"thread_id": c.thread, "task_id": c.key,
                                       "reason": c.signal.reason, "lease_seconds": 100, "now": 1002})
    elif protection == "damaged":
        monkeypatch.setattr(c.store.tasks, "load_report", lambda _: (None, {"error_type": "OSError"}))
    else:
        monkeypatch.setattr(ledger, "_runner_liveness", lambda _run: "unverifiable")
    before = c.repo.get_active_run(c.key)
    _sweep(c, "page", 1015)
    assert before == c.repo.get_active_run(c.key) and c.repo.history() == ([], [])


def _cancelled(c, *, confirmed):
    claim = _claim(c)
    c.repo.mark_run_running(c.key, claim.claim_id, now=1002)
    c.repo.cancel_job_runs(c.job, expected_version=c.repo.get_job(c.job)["version"])
    c.store.tasks.update_status({"task_id": c.key, "status": "cancelled", "expected_status": "active"})
    c.repo.record_cancel_cleanup(c.key, confirmed=confirmed)
    return claim


@pytest.mark.parametrize("confirmed", [False, True])
def test_abandoned_cancelled_execution_releases_lane_but_keeps_unknown_cleanup(case, confirmed):
    c = case
    claim = _cancelled(c, confirmed=confirmed)
    _sweep(c, "page", 1012)
    terminal = _closed(c, "cancelled" if confirmed else "unknown")
    assert terminal["cancel_cleanup_confirmed"] is confirmed
    if not confirmed:
        assert terminal["error_code"] == "SCHEDULER_CANCEL_CLEANUP_UNCONFIRMED"
        assert c.key in c.repo.get_job(c.job)["cancel_pending_run_ids"]
    assert not c.service.release(claim, now=1013)
    assert c.repo.reserve_manual_run(c.job, now=1014)["run_id"] != c.key


def test_cancelled_live_lane_is_not_a_cleanup_receipt(case):
    c = case
    _cancelled(c, confirmed=False)
    lane = c.store.claims.acquire({"thread_id": c.thread, "task_id": c.key,
                                   "reason": c.signal.reason, "lease_seconds": 100, "now": 1002})
    _sweep(c, "page", 1012)
    assert c.repo.get_active_run(c.key)["status"] == "running"
    c.store.claims.finish({"thread_id": c.thread, "claim_id": lane["claim_id"],
                           "task_id": c.key, "status": "cancelled", "now": 1013})
    _sweep(c, "page", 1014)
    _closed(c, "unknown")


def test_waiting_cancel_closes_only_terminal_runtime_tree(case):
    c = case
    claim = _claim(c)
    c.repo.mark_run_running(c.key, claim.claim_id, now=1002)
    chain = c.db.record_run_creation(owner_id=c.repo.owner["id"], conversation_task_id=c.key,
                                     thread_id=c.thread, run_id=c.key, role="main")
    assert c.db.get_task_run(chain["task_run_id"])["status"] == "created"
    assert c.db.get_attempt(chain["attempt_id"])["status"] == "running"
    c.service.park_waiting(claim, now=1003)
    c.repo.cancel_job_runs(c.job, expected_version=c.repo.get_job(c.job)["version"])
    c.db.settle_agent_run(agent_run_id=chain["agent_run_id"], attempt_id=chain["attempt_id"],
                          status="cancelled")
    settle_terminal_task_run(c.db, c.store, task_id=c.key)
    assert not c.db.get_task_run(chain["task_run_id"])["closed_at"]
    c.store.tasks.update_status({"task_id": c.key, "status": "cancelled", "expected_status": "active"})
    c.repo.record_cancel_cleanup(c.key, confirmed=True)
    assert c.service.reconcile_waiting_run(c.key, now=1004)["status"] == "cancelled"
    assert c.db.get_task_run(chain["task_run_id"])["closed_at"] > 0
