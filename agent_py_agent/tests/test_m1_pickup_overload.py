"""调度迟到不是用户的错；只有本监控连续占住下个周期才由本人选择间隔。"""
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.background_delivery import flush_attention
from agent_py_agent.agent.scheduler import SchedulerDueIndex
from agent_py_agent.agent.scheduler.repository import SchedulerRunFinish
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.tests.test_scheduler_pickup_lag import _interval, _start_due
from agent_py_agent.tests.test_scheduler_repository import _create, _every, _repository
from agent_py_agent.tests.test_scheduler_stuck_round_self_heal import OWNERS, _case, _job_runs


def _default_thread(agent):
    home = agent.home_paths
    return agent.conversation_store.threads.get_or_create({
        "channel": "chat", "channel_user_id": "local-agent", "channel_conversation_id": "default",
        "canonical_user_id": "local-agent", "owner_id": home.owner_id, "owner_home": str(home.owner_home_dir),
    })


def _rows(agent, thread):
    return [row.content for row in agent.conversation_store.messages.recent(thread.thread_id, limit=10)]


def _late(repo, job, cause):
    if cause == "queue":
        run, = repo.reserve_due_runs(now=1000)
        assert repo.observe_queued_pickup(run["run_id"], 1180)
        assert not repo.observe_queued_pickup(run["run_id"], 1181)
    else:
        for slot in (1000, 1060, 1120):
            if cause == "skip":
                assert not repo.reserve_due_runs(now=slot + 6)
                continue
            run, = repo.reserve_due_runs(now=slot)
            claim = repo.claim_run(run["run_id"], lease_seconds=60, now=slot + 40)
            if cause == "start":
                repo.mark_run_running(run["run_id"], claim["claim_id"], now=slot + 40)
                result = SchedulerRunFinish(status="done", now=slot + 41)
            else:
                result = SchedulerRunFinish(status="skipped", error_code="SCHEDULER_QUEUE_EXPIRED", now=slot + 41)
            repo.finish_run(run["run_id"], claim["claim_id"], result)
    return repo.get_job(job["job_id"])


def _pickup_notices(job):
    return [n for n in job.get("attention", {}).get("notices", ()) if n["event"] == "pickup_delay"]


@pytest.mark.parametrize("owner", OWNERS)
@pytest.mark.parametrize("cause", ["skip", "queue", "start", "expired"])
def test_lateness_alone_never_blames_one_job(tmp_path, owner, cause):
    agent, repo, job = _case(tmp_path, owner)
    job = _interval(repo, job, 60, 5 if cause == "skip" else 60)
    affected = _late(repo, job, cause)
    assert affected["attention"]["pickup_delay"]["count"] == 3
    assert not _pickup_notices(affected)
    assert flush_attention(agent, job["job_id"], now=1181)
    assert not agent.delivery_service.sent
    assert affected["status"] == "active" and not affected["consecutive_failures"]


def test_many_owners_one_verified_local_notice_without_monitor_data(tmp_path):
    admin, local_repo, local = _case(tmp_path, OWNERS[0])
    thread = _default_thread(admin)
    other, first_repo, first = _case(tmp_path, OWNERS[1])
    hints = loops._OwnerWakeHints(SimpleNamespace(agent=admin))
    try:
        hints.start()
        owners = [(local_repo, _interval(local_repo, local, 60, 5), "skip"),
                  (first_repo, _interval(first_repo, first, 60, 60), "queue")]
        for index, cause in enumerate(("start", "expired", "skip", "queue", "start")):
            repo = _repository(tmp_path, owner_id=f"synthetic-owner-{index}")
            repo.due_index = SchedulerDueIndex(hints.due_index.path)
            job, _ = _create(repo, name=f"private-name-{index}", schedule=_every(seconds=60),
                             grace=5 if cause == "skip" else 60)
            owners.append((repo, job, cause))
        jobs = [_late(repo, job, cause) for repo, job, cause in owners]
        assert not any(map(_pickup_notices, jobs))
        assert not other.delivery_service.sent
        deadline = time.monotonic() + 5
        while not _rows(admin, thread) and time.monotonic() < deadline:
            time.sleep(.01)
        text, = _rows(admin, thread)
        assert "调度" in text and "暂停" not in text and "间隔" not in text
        assert all(j["name"] not in text and j["owner"]["id"] not in text for j in jobs)
        assert admin.delivery_service.sent == [text]
    finally:
        hints.close()


def _finish(agent, identifier, duration):
    repo = agent.scheduler_repository
    slot = repo.get_job(identifier)["next_run_at"]
    service = agent.scheduler_service
    service.enqueue_ready_runs(now=slot)
    run, = _job_runs(repo, identifier)
    claim = _start_due(agent, run, slot)
    terminal = service.finish(claim, status="done", now=slot + duration)
    assert terminal["started_at"] == slot and terminal["ended_at"] == slot + duration
    assert flush_attention(agent, identifier, now=slot + duration)
    return repo.get_job(identifier)


@pytest.mark.parametrize("owner", OWNERS)
def test_repeated_own_overruns_prompt_once_and_flapping_does_not_rearm(tmp_path, owner):
    agent, repo, job = _case(tmp_path, owner)
    repo.interval_overlap_policy_provider = lambda: "skip"
    job = _interval(repo, job, 60, 60)
    key = job["job_id"]
    for duration in (75, 75):
        _finish(agent, key, duration)
        assert not agent.delivery_service.sent
    for duration in (75, 75, 1, 75, 75, 75):
        updated = _finish(agent, key, duration)
        assert updated["status"] == "active" and not updated["consecutive_failures"]
        assert len(agent.delivery_service.sent) == 1
    text, = agent.delivery_service.sent
    assert job["name"] in text and "调长间隔" in text and "暂停监控" in text
    source = agent.conversation_store.threads.require(job["source_thread_id"])
    if owner == "tui-local-main":
        assert _rows(agent, source).count(text) == 1
    else:
        assert not _rows(agent, source)


@pytest.mark.parametrize("owner", OWNERS)
def test_new_definition_and_legacy_unattributed_notices(tmp_path, owner):
    agent, repo, job = _case(tmp_path, owner)
    repo.interval_overlap_policy_provider = lambda: "skip"
    key = job["job_id"]
    _interval(repo, job, 60, 60)
    _finish(agent, key, 75)
    job = _finish(agent, key, 75)
    job = repo.update_job(key, expected_version=job["version"], now=1210, patch={"prompt": "另一项合成检查"})
    _finish(agent, key, 75)
    assert not agent.delivery_service.sent
    legacy = {"event": "pickup_delay", "status": "pending", "attempts": 0, "created_at": 1000,
              "cause_key": "interval_late", "notice_id": "legacy", "text": "旧版迟到提醒"}
    repo.update_job_attention(key, lambda row: {**row, "attention": {"notices": [legacy]}}, now=1410)
    assert flush_attention(agent, key, now=1410)
    assert not agent.delivery_service.sent


def test_concurrent_slow_runs_do_not_blame_any_owner(tmp_path):
    admin, _, _ = _case(tmp_path, OWNERS[0])
    hints = loops._OwnerWakeHints(SimpleNamespace(agent=admin))
    try:
        owners = []
        for index in range(3):
            repo = _repository(tmp_path, owner_id=f"synthetic-{index}")
            repo.due_index = SchedulerDueIndex(hints.due_index.path)
            repo.interval_overlap_policy_provider = lambda: "skip"
            job, _ = _create(repo, schedule=_every(seconds=60), grace=60)
            owners.append((repo, job["job_id"]))
        for slot in (1000, 1120, 1240):
            for repo, identifier in owners:
                run, = repo.reserve_due_runs(now=slot)
                claim = repo.claim_run(run["run_id"], lease_seconds=120, now=slot)
                repo.mark_run_running(run["run_id"], claim["claim_id"], now=slot)
                repo.finish_run(run["run_id"], claim["claim_id"], SchedulerRunFinish(status="done", now=slot + 75))
                assert not _pickup_notices(repo.get_job(identifier))
        assert hints._pickup_pressure.due_notice()
        # 网关已恢复、仅同一项仍然超时：窗口内的观测不能用，之后三轮应当恢复个人判断。
        for slot in (1360, 1480, 1600, 1720, 1840, 1960):
            run, = repo.reserve_due_runs(now=slot)
            claim = repo.claim_run(run["run_id"], lease_seconds=120, now=slot)
            repo.mark_run_running(run["run_id"], claim["claim_id"], now=slot)
            repo.finish_run(run["run_id"], claim["claim_id"], SchedulerRunFinish(status="done", now=slot + 75))
            assert len(_pickup_notices(repo.get_job(identifier))) == int(slot == 1960)
    finally:
        hints.close()
    assert all(repo.due_index.gateway_pickups() is None for repo, _ in owners)


def test_quorum_is_per_home_bounded_retries_local_only_and_recovers(tmp_path):
    from agent_py_agent.agent.scheduler.watchdog import (
        PICKUP_COOLDOWN_SECONDS,
        SHARED_MIN_COUNT,
        SHARED_WINDOW_SECONDS,
    )

    admin, _, _ = _case(tmp_path, OWNERS[0])
    hints = loops._OwnerWakeHints(SimpleNamespace(agent=admin))
    try:
        window = hints._pickup_pressure
        assert SchedulerDueIndex(tmp_path / "unrelated" / "due.sqlite3").gateway_pickups() is None
        for at in (700, 710, 720):
            window.observe(("feishu", "user", "one"), at)
        window.observe(("feishu", "user", "two"), 1000)
        window.observe(("feishu", "user", "three"), 1001)
        assert not window.due_notice()
        window.observe(("feishu", "user", "one"), 1000)
        key = window.due_notice()
        assert key
        # 本机默认会话尚不存在。即使已验证外部管理员也不能改投。
        hints._deliver_pickup_notice(key)
        assert not admin.delivery_service.sent and not window.due_notice() and window.retry_delay() > 0
        thread = _default_thread(admin)
        hints._deliver_pickup_notice(key)
        assert len(_rows(admin, thread)) == 1 and window.retry_delay() is None
        for index in range(800):
            window.observe(("feishu", "user", f"user-{index}"), 1001 + index)
        assert len(window._latest) == SHARED_MIN_COUNT and not window.due_notice()
        after = 1800 + PICKUP_COOLDOWN_SECONDS + SHARED_WINDOW_SECONDS
        for index in range(SHARED_MIN_COUNT):
            window.observe(("feishu", "user", f"user-{index}"), after)
        assert window.due_notice() and window.due_notice() != key
        hints._deliver_pickup_notice(window.due_notice())
        assert len(_rows(admin, thread)) == 2
    finally:
        hints.close()


def test_owner_cooldown_survives_sending_recovery_and_another_episode(tmp_path):
    from agent_py_agent.agent.scheduler.monitor_attention import record_notice_results
    from agent_py_agent.agent.scheduler.watchdog import PICKUP_COOLDOWN_SECONDS

    repo = _repository(tmp_path)
    repo.interval_overlap_policy_provider = lambda: "skip"
    job, _ = _create(repo, schedule=_every(seconds=60), grace=60)
    key = job["job_id"]

    def run(duration):
        slot = repo.get_job(key)["next_run_at"]
        row, = repo.reserve_due_runs(now=slot)
        claimed = repo.claim_run(row["run_id"], lease_seconds=120, now=slot)
        repo.mark_run_running(row["run_id"], claimed["claim_id"], now=slot)
        repo.finish_run(row["run_id"], claimed["claim_id"], SchedulerRunFinish(status="done", now=slot + duration))
        return _pickup_notices(repo.get_job(key))

    assert not run(60) and not run(75) and not run(75)
    first, = run(75)
    at = first["created_at"]
    repo.update_job_attention(key, lambda row: record_notice_results(row, {first["notice_id"]: "sent"}, now=at), now=at)
    for duration in (1, 75, 75, 75):
        assert not run(duration)
    # 重新打开同一账本，跨过冷却期以后新一段连续超时可以再次通知。
    repo = _repository(tmp_path)
    repo.interval_overlap_policy_provider = lambda: "skip"
    for _ in range(PICKUP_COOLDOWN_SECONDS // 60):
        assert not run(1)
    assert not run(75) and not run(75)
    second, = run(75)
    assert second["notice_id"] != first["notice_id"]


@pytest.mark.parametrize("duration,gap,expected", [(105, 0, 1), (130, 0, 1), (130, 45, 0)])
def test_default_backlog_requires_prior_occupancy_and_immediate_start(tmp_path, duration, gap, expected):
    repo = _repository(tmp_path)
    job, _ = _create(repo, schedule=_every(seconds=60), grace=60)
    now = 1000
    for _ in range(3):
        run, = repo.reserve_due_runs(now=now)
        claimed = repo.claim_run(run["run_id"], lease_seconds=300, now=now)
        repo.mark_run_running(run["run_id"], claimed["claim_id"], now=now)
        repo.finish_run(run["run_id"], claimed["claim_id"], SchedulerRunFinish(status="done", now=now + duration))
        now += duration + gap
    assert len(_pickup_notices(repo.get_job(job["job_id"]))) == expected


@pytest.mark.parametrize("owner", OWNERS)
def test_transient_effect_read_after_stop_keeps_the_shared_window(tmp_path, owner, monkeypatch):
    from agent_py_agent.agent.conversation import task_resources
    from agent_py_agent.agent.io.readonly_sqlite import ProjectionReadUnavailableError
    from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest
    from agent_py_agent.tests.test_scheduler_stall_watchdog import _advance, _park_manual, _terminal

    agent, repo, anchor = _case(tmp_path, owner)
    # 固定另一个 600 秒监控跨期后立即占队，而不依赖本机时钟恰好落在宽限前半段。
    at = anchor["next_run_at"] + 600
    jobs = [repo.create_job(SchedulerJobCreateRequest(
        name=f"手动合成巡检{i}", prompt="检查", thread_id=anchor["source_thread_id"], creator=anchor["creator"],
        schedule=_every(at + 86400, 3600), now=at - 60))[0] for i in range(3)]
    runs = [_park_manual(agent, job, at) for job in jobs]
    queued, = _job_runs(repo, anchor["job_id"])
    assert queued["scheduled_for"] == at
    last = runs[-1]["run_id"]
    supervisor = agent.scheduler_service.round_supervision
    observe, stop = supervisor.observe, agent.scheduler_service.cancellation_handler
    runtime = task_resources.round_runtime_facts
    deferred, cancelled, reads = [], [], []

    def busy(row):
        if row["run_id"] == last and "cursor" in row["watchdog"] and len(deferred) < 2:
            deferred.append(True)
            raise BlockingIOError("busy")
        return observe(row)

    def cancel(row):
        cancelled.append((row["run_id"], row["claim_epoch"], row["definition_generation"]))
        return stop(row)

    def facts(host, row, children):
        if row["run_id"] == last and row.get("cancel_requested_at"):
            reads.append((row["cancel_requested_at"] - at, row["claim_epoch"], row["definition_generation"]))
            if len(reads) == 1:
                raise ProjectionReadUnavailableError("busy", reason="projection_generation_changed", retryable=True)
        return runtime(host, row, children)

    monkeypatch.setattr(supervisor, "observe", busy)
    monkeypatch.setattr(agent.scheduler_service, "cancellation_handler", cancel)
    monkeypatch.setattr(task_resources, "round_runtime_facts", facts)
    _advance(agent, at + 4000, ticks=6)
    terminals = [_terminal(repo, run) for run in runs]
    assert all(row["error_code"] == "SCHEDULER_OUTPUT_STALLED" for row in terminals)
    assert [row["ended_at"] - at for row in terminals] == [4305, 4305, 4915]
    assert reads == [(4915, runs[-1]["claim_epoch"], runs[-1]["definition_generation"])] * 2
    assert sorted(cancelled) == sorted((r["run_id"], r["claim_epoch"], r["definition_generation"]) for r in runs)
    assert not any(_job_runs(repo, job["job_id"]) for job in jobs)
    assert not agent.delivery_service.sent


@pytest.mark.parametrize("reason,retryable,attempts", [
    ("projection_read_deadline", True, 2), ("projection_generation_changed", False, 1),
    ("projection_file_missing", False, 1),
])
def test_unverified_effects_after_stop_never_authorize_makeup(tmp_path, monkeypatch, reason, retryable, attempts):
    from agent_py_agent.agent.conversation import task_resources
    from agent_py_agent.agent.io.readonly_sqlite import ProjectionReadUnavailableError
    from agent_py_agent.agent.scheduler.watchdog import STALL_WINDOW_SECONDS
    from agent_py_agent.tests.test_scheduler_stall_watchdog import _park_manual

    agent, repo, job = _case(tmp_path, OWNERS[0])
    run = _park_manual(agent, job, time.time())
    due = run["watchdog"]["check_at"]
    supervisor = agent.scheduler_service.round_supervision
    supervisor._check(run, due)
    original = task_resources.round_runtime_facts
    calls = []

    def unreadable(host, row, children):
        if row.get("cancel_requested_at"):
            calls.append(row["run_id"])
            raise ProjectionReadUnavailableError("unavailable", reason=reason, retryable=retryable)
        return original(host, row, children)

    monkeypatch.setattr(task_resources, "round_runtime_facts", unreadable)
    supervisor._check(repo.get_active_run(run["run_id"]), due + STALL_WINDOW_SECONDS)
    waiting, = _job_runs(repo, job["job_id"])
    assert waiting["run_id"] == run["run_id"] and waiting["cancel_initiated_by"] == "system"
    assert waiting["watchdog"]["check_at"] == due + 2 * STALL_WINDOW_SECONDS
    assert calls == [run["run_id"]] * attempts
    assert not agent.delivery_service.sent


@pytest.mark.parametrize("owner", OWNERS)
def test_queue_fact_emits_once_after_commit_without_new_clock_fields(tmp_path, owner, monkeypatch):
    from agent_py_agent.agent.assets import asset_root_lock_held

    agent, repo, anchor = _case(tmp_path, owner)
    run, = repo.reserve_due_runs(now=anchor["next_run_at"])
    due = run["scheduled_for"] + 3 * 600
    events = []
    publish = repo.due_index.gateway_pickups
    write = repo._write_store_unlocked

    def lookup():
        events.append(("lookup", asset_root_lock_held(repo.root.parent.parent)))
        return publish()

    def saved(*args, **kwargs):
        result = write(*args, **kwargs)
        events.append("committed")
        return result

    def refused(*args, **kwargs):
        raise BlockingIOError("not committed")

    window = SimpleNamespace(observe=lambda key, stamp: events.append((key, stamp)))
    remove = repo.due_index.bind_gateway_pickups(window)
    monkeypatch.setattr(repo.due_index, "gateway_pickups", lookup)
    try:
        monkeypatch.setattr(repo, "_write_store_unlocked", refused)
        with pytest.raises(BlockingIOError):
            repo.observe_queued_pickup(run["run_id"], due)
        assert events == []
        monkeypatch.setattr(repo, "_write_store_unlocked", saved)
        assert repo.observe_queued_pickup(run["run_id"], due)
        assert not repo.observe_queued_pickup(run["run_id"], due + 1)
        identity = tuple(repo.due_owner[k] for k in ("provider", "kind", "id"))
        assert events == ["committed", ("lookup", False), (identity, due)]
        streak = repo.get_job(anchor["job_id"])["attention"]["pickup_delay"]
        assert streak == {"generation": anchor["definition_generation"], "count": 3, "replacement": None}
    finally:
        remove()


def test_skip_batch_is_one_owner_observation_without_closeout_registry_work(tmp_path, monkeypatch):
    repo = _repository(tmp_path)
    repo.due_index = SchedulerDueIndex(tmp_path / "due.sqlite3")
    jobs = [_create(repo, schedule=_every(seconds=60), name=f"巡检{i}", source_request_id=f"req{i}", grace=5)[0]
            for i in range(4)]
    events = []
    write = repo._write_store_unlocked

    def saved(*args, **kwargs):
        result = write(*args, **kwargs)
        events.append("committed")
        return result

    def window():
        events.append("lookup")
        return SimpleNamespace(observe=lambda key, stamp: events.append(stamp))

    monkeypatch.setattr(repo, "_write_store_unlocked", saved)
    monkeypatch.setattr(repo.due_index, "gateway_pickups", window)
    assert not repo.reserve_due_runs(now=1006)
    assert events == ["committed", "lookup", 1006]
    for job in jobs:
        streak = repo.get_job(job["job_id"])["attention"]["pickup_delay"]
        assert set(streak) == {"generation", "count", "replacement"}
    events.clear()
    manual = repo.reserve_manual_run(jobs[0]["job_id"], now=1010)
    claim = repo.claim_run(manual["run_id"], lease_seconds=60, now=1015)
    repo.mark_run_running(manual["run_id"], claim["claim_id"], now=1015)
    repo.finish_run(manual["run_id"], claim["claim_id"], SchedulerRunFinish(status="done", now=1016))
    assert events == ["committed"] * 4


def test_committed_misfire_ignores_missing_invalid_and_stale_job(tmp_path, monkeypatch):
    repo = _repository(tmp_path)
    job, _ = _create(repo, grace=5)
    assert not repo.reserve_due_runs(now=1006)
    job = repo.get_job(job["job_id"])
    row = {"owner": job["owner"], "job_id": job["job_id"], "trigger": "due", "ended_at": 1006,
           "definition_generation": job["definition_generation"], "error_code": "SCHEDULER_MISFIRE_GRACE_EXPIRED"}
    published = []
    monkeypatch.setattr(repo, "_publish_pickup_lag", published.append)
    repo._publish_skipped_pickup({"jobs": {}}, [row])
    for stale in (None, [], {**job, "schedule": "invalid"}, {**job, "definition_generation": 0}):
        repo._publish_skipped_pickup({"jobs": {job["job_id"]: stale}}, [row])
    store = {"jobs": {job["job_id"]: job}}
    repo._publish_skipped_pickup(store, [{**row, "definition_generation": 99}, {**row, "ended_at": None}])
    assert not published
    repo._publish_skipped_pickup(store, [row])
    assert published == [1006]


@pytest.mark.parametrize("paged", [False, True])
def test_legacy_expired_queue_emits_only_on_first_canonical_append(tmp_path, paged, monkeypatch):
    from agent_py_agent.agent.assets import asset_root_lock_held
    from agent_py_agent.agent.scheduler.dispatch import SchedulerTickPage
    from agent_py_agent.agent.scheduler.repository import scheduler_tick_deadline

    repo = _repository(tmp_path)
    _create(repo)
    run, = repo.reserve_due_runs(now=1000)
    legacy = {**run, "status": "unknown", "ended_at": 1200, "error_code": "SCHEDULER_QUEUE_EXPIRED"}
    observed = []
    monkeypatch.setattr(repo, "_publish_pickup_lag",
                        lambda at: observed.append((at, asset_root_lock_held(repo.root.parent.parent))))
    for _ in range(2):
        with repo._mutation_scope() as (store, admission):
            store["runs"][run["run_id"]] = dict(legacy)
            repo._write_store_unlocked(store, admission)
        if paged:
            after = None
            for _slice in range(8):
                page = SchedulerTickPage(time.monotonic() + .075, 16, after)
                with scheduler_tick_deadline(page.deadline):
                    recovered = repo.recover_interrupted_executions(now=1300, page=page)
                if recovered:
                    break
                after = page.after
        else:
            recovered = repo.recover_interrupted_executions(now=1300)
        assert recovered == [run["run_id"]]
        assert observed == [(1200, False)]
