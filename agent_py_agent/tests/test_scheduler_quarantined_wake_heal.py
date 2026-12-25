"""隔离的定时唤醒让出原轮次，后续周期和聊天提醒继续。"""
from __future__ import annotations

import json
import time

import pytest

from agent_py_agent.agent.conversation.host_notices import pending_host_notices
from agent_py_agent.agent.conversation.wake_attempt_tracking import quarantine_wake
from agent_py_agent.agent.conversation.wake_poison import (
    WAKE_POISON_SAME_CAUSE_LIMIT_COUNT,
    verdict_for_missing_report,
)
from agent_py_agent.agent.scheduler import repository as scheduler_repository
from agent_py_agent.agent.scheduler.dispatch import (
    SchedulerTickPage,
    SchedulerTickProgress,
    _dispatch_queued_runs,
)
from agent_py_agent.tests.test_scheduler_script_tool_monitor import _round, _script_monitor

QUARANTINED = "SCHEDULER_WAKE_QUARANTINED"


@pytest.fixture(params=[("local", "main"), ("feishu", "ou_monitor_fixture")], ids=["tui", "feishu"])
def monitor(request, tmp_path):
    provider, owner_id = request.param
    case = _script_monitor(tmp_path, tmp_path / "home", provider, owner_id)
    try:
        yield case
    finally:
        case.agent.scheduler_service.monitor_pool.shutdown()


def _ready(case, now):
    case.agent.scheduler_service.enqueue_ready_runs(now=now)
    run, = case.agent.scheduler_repository.queued_runs(now=now)
    wake = case.agent.conversation_store.wakes.pending_one(run["wake_signal_id"])
    assert wake is not None and wake.dedupe_key == f"scheduler-run:{run['run_id']}"
    return run, wake


def _dispatch(case, now):
    page = SchedulerTickPage(time.monotonic() + 10, 16)
    return _dispatch_queued_runs(case.agent.scheduler_service, now=now, limit=16, page=page)


def _seed_quarantine(case, wake, now):
    wakes = case.agent.conversation_store.wakes
    for step in range(WAKE_POISON_SAME_CAUSE_LIMIT_COUNT):
        outcome = wakes.attempts.record(wake, verdict_for_missing_report(), now=now + step)
    assert outcome.decision is not None and outcome.decision.reason_code == "run:no_report"
    quarantine_wake(case.scheduler, wake, outcome.decision, now=now + WAKE_POISON_SAME_CAUSE_LIMIT_COUNT)
    assert wakes.delivery_receipt(wake.thread_id, wake.dedupe_key) == "failed_permanently"


def _reproduce_quarantine(case, wake, monkeypatch):
    with monkeypatch.context() as dropped:
        dropped.setattr("agent_py_agent.agent.conversation.background_claim.run_with_heartbeat",
                        lambda *args, **kwargs: None)
        for step in range(WAKE_POISON_SAME_CAUSE_LIMIT_COUNT):
            assert case.scheduler.tick_thread(wake.thread_id, now=1001 + step * 400) == []
    store = case.agent.conversation_store
    assert store.wakes.delivery_receipt(wake.thread_id, wake.dedupe_key) == "failed_permanently"
    assert store.tasks.load(wake.root_task_id).status == "active"


def _history(case):
    rows, errors = case.agent.scheduler_repository.history(job_id=case.job_id)
    assert not errors
    return rows


def _assert_settled(case, run_id, *, status="failed", code=QUARANTINED):
    assert case.agent.scheduler_repository.get_active_run(run_id) is None
    row, = [item for item in _history(case) if item["run_id"] == run_id]
    assert (row["status"], row["error_code"]) == (status, code)
    return row


def _notices(case):
    return [envelope.content for context, envelope, _receipt in case.agent.delivery_service.attempts
            if context.idempotency_key.startswith("monitor-attention:")]


def _assert_failure_notice(case, run):
    notice, = _notices(case)
    assert QUARANTINED in notice and "你可以回复「查看详情」或「暂停监控」" in notice
    assert all(word not in notice for word in ("CLI", "终端", "my-agent "))
    store = case.agent.conversation_store
    assert not any(row.source == "wake_poison" for row in pending_host_notices(store, run["thread_id"]))
    if case.agent.home_paths.owner_provider == "local":
        transcript = store.messages.recent(case.origin.thread_id, limit=20)
        messages = [row.content for row in transcript if (row.metadata or {}).get("monitor_attention_notice")]
        assert messages == [notice]
    else:
        (sent, receipt), = [(context, receipt) for context, _, receipt in case.agent.delivery_service.attempts
                            if context.idempotency_key.startswith("monitor-attention:")]
        assert (sent.channel, sent.target, receipt.delivery_status) == (
            "feishu", case.origin.canonical_user_id, "sent")


def _deliver_attention(case, now):
    job = case.agent.scheduler_repository.get_job(case.job_id)
    case.scheduler.tick_thread(job["thread_id"], now=now)


def test_queued_wake_heals_and_next_occurrence_runs(monitor, monkeypatch):
    case = monitor
    agent = case.agent
    repo = agent.scheduler_repository
    run, = repo.reserve_due_runs(now=1000, limit=16)
    assert run["status"] == "queued" and not run.get("wake_signal_id")
    assert not _history(case)

    wake_id, = _dispatch(case, 1000)
    store = agent.conversation_store
    wake = store.wakes.pending_one(wake_id)
    assert wake is not None and wake.root_task_id == run["run_id"]
    assert _dispatch(case, 1000) == [wake_id]
    assert repo.get_active_run(run["run_id"])["status"] == "queued" and not _history(case)

    _reproduce_quarantine(case, wake, monkeypatch)
    db = agent.subagents.runtime_db
    receipt = db.record_run_creation(owner_id=agent.home_paths.owner_id, conversation_task_id=run["run_id"],
                                     thread_id=wake.thread_id, run_id=run["run_id"], role="main",
                                     attempt_status="pending")
    db.settle_agent_run(agent_run_id=receipt["agent_run_id"], attempt_id=receipt["attempt_id"],
                        status="cancelled", expected_attempt_status="pending", require_no_tool_operations=True)
    assert db.get_task_run(receipt["task_run_id"])["closed_at"] == 0

    agent.scheduler_service.enqueue_ready_runs(now=5000)
    _assert_settled(case, run["run_id"])
    assert store.tasks.load(run["run_id"]).status == "cancelled"
    assert db.get_task_run(receipt["task_run_id"])["closed_at"] > 0
    assert len(_history(case)) == 1
    _deliver_attention(case, 5001)
    _assert_failure_notice(case, run)

    case.scripts.save_script(case.script, "import json\nprint(json.dumps({'marker': 'next round executed'}))")
    later = _round(case, repo.get_job(case.job_id)["next_run_at"])
    assert later["run_id"] != run["run_id"] and later["status"] == "done"
    assert json.loads(later["response"])["output_data"] == {"marker": "next round executed"}


def test_same_quarantine_cause_has_one_notice(monitor):
    case = monitor
    repo = case.agent.scheduler_repository
    service = case.agent.scheduler_service
    ids = []
    now = 1000
    for _ in range(2):
        run, wake = _ready(case, now)
        _seed_quarantine(case, wake, now + 1)
        service.enqueue_ready_runs(now=now + 10)
        _assert_settled(case, run["run_id"])
        ids.append(run["run_id"])
        _deliver_attention(case, now + 11)
        _assert_failure_notice(case, run)
        now = repo.get_job(case.job_id)["next_run_at"]
    assert len(set(ids)) == len(_history(case)) == 2
    episode = repo.get_job(case.job_id)["attention"]["episode"]
    assert (episode["error_code"], episode["count"]) == (QUARANTINED, 2)


def test_quarantined_claim_keeps_started_round_unknown_and_closes_unstarted_round(monitor, monkeypatch):
    case = monitor
    repo = case.agent.scheduler_repository
    service = case.agent.scheduler_service
    with case.agent.subagents.runtime_db.transaction() as conn:  # 这里用假时刻，执行账要比它早
        conn.execute("UPDATE metadata SET value='0' WHERE key='records_since'")
    run, wake = _ready(case, 1000)
    started = service.claim_wake(wake, lease_seconds=20, now=1001).claim
    assert started is not None and started.run["claim_epoch"] == 1
    repo.mark_run_running(started.run_id, started.claim_id, now=1002)
    _seed_quarantine(case, wake, 1003)
    with monkeypatch.context() as expired:
        expired.setattr(scheduler_repository, "_process_state", lambda _pid: "dead")
        service.enqueue_ready_runs(now=1022)
    # 进程没了、什么都没启动过：这一轮先回队列，再因唤醒已隔离收口。
    _assert_settled(case, run["run_id"], status="unknown")
    assert repo.claim_run(run["run_id"], lease_seconds=10, now=1023) is None

    due = repo.get_job(case.job_id)["next_run_at"]
    later, wake = _ready(case, due)
    waiting = service.claim_wake(wake, lease_seconds=20, now=due + 1).claim
    assert waiting is not None and waiting.run["claim_epoch"] == 1 and not waiting.run["started_at"]
    _seed_quarantine(case, wake, due + 2)
    service.enqueue_ready_runs(now=due + 10)
    assert repo.get_active_run(later["run_id"])["status"] == "claimed"
    with monkeypatch.context() as expired:
        expired.setattr(scheduler_repository, "_process_state", lambda _pid: "dead")
        service.enqueue_ready_runs(now=due + 22)
    _assert_settled(case, later["run_id"])
    assert case.agent.conversation_store.tasks.load(later["run_id"]).status == "cancelled"


def test_first_dispatch_heals_a_persisted_legacy_quarantine(monitor, monkeypatch):
    case = monitor
    agent = case.agent
    repo = agent.scheduler_repository
    job = repo.get_job(case.job_id)
    rule = {key: job["rules"][0][key] for key in ("id", "name", "use_llm", "tool", "schedule")}
    repo.update_job(case.job_id, expected_version=job["version"], now=900,
                    patch={"rules": [rule, {**rule, "id": "second-check", "name": "第二条规则"}]})
    agent.scheduler_service.enqueue_ready_runs(now=1000)
    runs = repo.queued_runs(now=1000)
    assert {run["rule_id"] for run in runs} == {"probe", "second-check"}
    for run in runs:
        wake = agent.conversation_store.wakes.pending_one(run["wake_signal_id"])
        assert wake is not None
        _reproduce_quarantine(case, wake, monkeypatch)
    # 模拟升级后的新进程读取旧调度账和已经落盘的唤醒结案。
    service = agent.scheduler_service
    service._tick_progress = SchedulerTickProgress()
    now = 1000 + 48 * 3600
    assert all(repo.get_active_run(run["run_id"])["status"] == "queued" for run in runs)
    _dispatch(case, now)
    for run in runs:
        _assert_settled(case, run["run_id"])
    service._tick_progress._publish_pending_attention(service, SchedulerTickPage(time.monotonic() + 10, 16))
    _deliver_attention(case, now)
    for run in runs:
        _assert_failure_notice(case, run)
    assert len(_history(case)) == len(runs) == 2


@pytest.mark.parametrize("sliced", [True, False])
def test_unreadable_queued_wake_leaves_other_lanes_dispatchable(monitor, sliced, caplog):
    from agent_py_agent.agent.user_space import kept_files

    agent = monitor.agent
    repo = agent.scheduler_repository
    store = agent.conversation_store
    job = repo.get_job(monitor.job_id)
    rule = {key: job["rules"][0][key] for key in ("id", "name", "use_llm", "tool", "schedule")}
    repo.update_job(monitor.job_id, expected_version=job["version"], now=900,
                    patch={"rules": [rule, {**rule, "id": "peer", "name": "独立规则"}]})
    repo.reserve_due_runs(now=1000, limit=16)
    first, peer = repo.queued_runs(now=1000)
    first_id, peer_id = _dispatch(monitor, 1000)
    wake = store.wakes.pending_one(first_id)
    assert wake.root_task_id == first["run_id"]
    source = store.storage.wake_signal_path(wake)
    original = kept_files.read(source)
    kept_files.write(source, original[:len(original) // 2])

    if sliced:
        ready = _dispatch(monitor, 1001)
    else:
        ready = agent.scheduler_service.enqueue_ready_runs(now=1001)
    assert ready == [peer_id]
    assert store.wakes.pending_one(peer_id).root_task_id == peer["run_id"]
    assert repo.get_active_run(first["run_id"])["status"] == "queued"
    assert not _history(monitor)
    assert first["run_id"] in caplog.text and "WAKE_LOCATOR_SOURCE_UNREADABLE" in caplog.text
    kept_files.write(source, original)
    assert _dispatch(monitor, 1002) == [first_id, peer_id]


def test_unreadable_last_wake_keeps_the_run_and_resets_the_dispatch_page(monitor):
    from agent_py_agent.agent.runtime_errors import WakeLocatorSourceUnreadableError
    from agent_py_agent.agent.user_space import kept_files

    run, wake = _ready(monitor, 1000)
    agent = monitor.agent
    path = agent.conversation_store.storage.wake_signal_path(wake)
    kept_files.write(path, b"")
    page = SchedulerTickPage(float("inf"), 1)
    with pytest.raises(WakeLocatorSourceUnreadableError):
        _dispatch_queued_runs(agent.scheduler_service, now=1001, limit=1, page=page)
    assert page.after is None
    current = agent.scheduler_repository.get_active_run(run["run_id"])
    assert (current["status"], current["wake_signal_id"]) == ("queued", wake.wake_signal_id)
    assert not _history(monitor)


@pytest.mark.parametrize("damage", [b"\xff", b'{"thread_id":', b""])
def test_unreadable_original_only_holds_its_proven_run(monitor, damage):
    from agent_py_agent.agent.agent_core.runtime.guidance import _pending_task_events
    from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
    from agent_py_agent.agent.conversation.store_wake_publication import (
        advance_root_wake_index_report,
    )
    from agent_py_agent.agent.conversation.task_follow_up import (
        FOLLOW_UP_PENDING_WAKES,
        FollowUpQuery,
        task_follow_up_facts,
    )
    from agent_py_agent.agent.conversation.task_promotion import (
        conversation_task_has_unseen_lifecycle_wakes,
    )
    from agent_py_agent.agent.user_space import kept_files

    agent = monitor.agent
    storage = agent.conversation_store.storage
    run, wake = _ready(monitor, 1000)
    source = storage.wake_signal_path(wake)
    receipt = storage.wake_dedupe_path(wake.thread_id, wake.dedupe_key)
    original = kept_files.read(receipt)
    kept_files.write(source, damage)

    def held(task_id):
        query = FollowUpQuery(wake.thread_id, task_id)
        return any(key == FOLLOW_UP_PENDING_WAKES for key, _ in task_follow_up_facts(agent, query).unreadable)

    assert held("independent")
    # 升级清点依次读紧急、普通和去重目录，前两页还没有归属证据。
    advance_root_wake_index_report(storage, 64, rebuild=True)
    advance_root_wake_index_report(storage, 64)
    assert held("independent")
    page = advance_root_wake_index_report(storage, 64)
    assert page.can_observe_roots and page.faults
    assert held(run["run_id"])
    assert not held("independent")
    assert kept_files.read(source) == damage and kept_files.read(receipt) == original
    store = agent.conversation_store
    assert conversation_task_has_unseen_lifecycle_wakes(store, run["run_id"])
    blocked = conversation_task_has_unseen_lifecycle_wakes(store, "independent")
    own = store.wakes.raise_signal({"thread_id": wake.thread_id, "root_task_id": "independent",
                                    "reason": "subagent_runner_finished", "urgency": "normal"})
    params = RunParams(task_id="independent", request_id="independent")
    events = _pending_task_events(agent, params)
    assert (blocked, [item.wake_signal_id for item in events]) == (False, [own.wake_signal_id])
    assert conversation_task_has_unseen_lifecycle_wakes(store, "independent")
    assert store.wakes.mark_handled(own.wake_signal_id) is not None
    # 清点后回执变了，旧定位不能证明这份坏件仍然属于别的轮次。
    kept_files.write(receipt, original[:len(original) // 2])
    assert held("independent")
    replaced = json.loads(original)
    replaced["signal"]["root_task_id"] = "independent"
    kept_files.write(receipt, json.dumps(replaced).encode())
    assert held(run["run_id"])
