"""定时任务 waiting 死锁的修复：一轮结束后任务仍是 active 时，只有结构化后续工作事实存在才进 waiting。

背景（2026-09-29 my-agent-2/4）：run_command 结果未知 → 回合 unfinished → 任务仍 active → 旧逻辑无条件 park_waiting，
而 waiting 只在任务终态时才对账、同一 job 有 run 就跳过派发 → 定时任务永久停摆。
这里用真实 SimpleAgent、真实调度账本和会话存储验证：没有后续工作就把任务标为 blocked、run 记 failed、排宿主提示，
job 下一周期照常派发；有后续工作照常 waiting（对照）；存量 waiting 经对账出口解开；判定只读结构化事实。
"""
from __future__ import annotations

import json
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.host_notices import pending_host_notices
from agent_py_agent.agent.conversation.models import BackgroundMainAgentReport
from agent_py_agent.agent.conversation.runtime import _finish_scheduler_wake_claim
from agent_py_agent.agent.conversation.task_follow_up import (
    FOLLOW_UP_ACTIVE_GOAL,
    FOLLOW_UP_ENABLED_POLICY,
    FOLLOW_UP_OPEN_SUBAGENTS,
    FOLLOW_UP_PENDING_GUIDANCE,
    FOLLOW_UP_PENDING_PROCESS,
    FOLLOW_UP_PENDING_WAKES,
    FOLLOW_UP_TASK_UNAVAILABLE,
    FOLLOW_UP_UNSETTLED_SUBAGENT,
    GRACE_BOUND_FACTS,
    FollowUpFacts,
    FollowUpQuery,
    task_follow_up_facts,
)
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.scheduler.active_run_closeout import (
    SCHEDULED_TASK_FOLLOW_UP_UNREADABLE,
    SCHEDULED_TASK_TOOL_OUTCOME_UNKNOWN,
    SCHEDULED_TASK_UNFINISHED,
    SCHEDULED_TASK_WAITING_WITHOUT_FOLLOW_UP,
    waiting_grace_seconds,
)
from agent_py_agent.agent.scheduler.service import (
    SchedulerRunClaim,
    SchedulerService,
    scheduler_terminal_status_for_task,
)
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.tests.test_scheduler_runtime import _create_job

BROKEN_REPORT = {"category": "data_corruption", "error_type": "DataCorruptionError", "path": ""}
BROKEN_CODE = "data_corruption:DataCorruptionError"
NEXT_PERIOD = 1_600  # every 600 s，锚点 1000：预约第一次时 next_run_at 已推进到 1600
GRACE = 600.0
UNREADABLE_DEADLINE = 6 * GRACE
CONFIRM = 60.0  # 按"没有后续工作"结算的第二次确认，至少隔一个存量判定周期


def _setup(tmp_path, **config):
    agent = SimpleAgent(AgentConfig(enable_tools=False, memory_path="memory.jsonl", **config), tmp_path)
    store = agent.conversation_store
    thread = store.threads.get_or_create({
        "canonical_user_id": "user-1", "channel": "internal", "channel_conversation_id": "thread-diag",
        "channel_user_id": "user-1", "now": 900.0,
    })
    _create_job(agent, thread.thread_id, "diag")
    run = agent.scheduler_repository.reserve_due_runs(now=1_000)[0]
    claimed = agent.scheduler_repository.claim_run(str(run["run_id"]), lease_seconds=300, now=1_001)
    claim = SchedulerRunClaim(run_id=str(run["run_id"]), claim_id=str(claimed["claim_id"]), run=claimed)
    agent.scheduler_repository.mark_run_running(claim.run_id, claim.claim_id, now=1_002)
    store.tasks.bind({"thread_id": thread.thread_id, "task_id": claim.run_id, "goal": "定时诊断", "now": 1_002})
    return agent, store, thread, claim


def _finish(agent, thread, claim, **fields):
    wake_id = fields.pop("wake_id", "wake-diag")
    scheduler = fields.pop("scheduler", None) or SimpleNamespace(scheduler_service=agent.scheduler_service,
                                                                 _wake_retry_after={})
    report = BackgroundMainAgentReport(
        thread_id=thread.thread_id, task_id=claim.run_id, reason="scheduled_job_due", response="本轮停下",
        route_channel="internal", route_target="", created_at=1_003, wake_handled=True, task_status="active",
        **fields,
    )
    returned = _finish_scheduler_wake_claim(scheduler, SimpleNamespace(wake_signal_id=wake_id), report,
                                            claim=claim, now=1_003)
    return report, returned


# 函数用途: 按新查询对象调用后续工作判定；recent 为“子代理刚终态”窗口秒数。
def _facts(agent, thread_id, task_id, **options):
    recent, ignored = options.pop("recent", 0.0), tuple(options.pop("ignored", ()))
    return task_follow_up_facts(agent, FollowUpQuery(thread_id, task_id, ignored, **options), recent_seconds=recent)


# LLM: 仅隔离 waiting 判定的进程内测试状态，并同步旧用例的双钟流逝；睡眠场景另注入独立时钟，不替换业务判据。
# 函数用途: 保持每个 waiting 回归独立，为后续暂停故障注入准备普通流逝对照。
@pytest.fixture(autouse=True)
def _fresh_throttles(monkeypatch):
    from agent_py_agent.agent.scheduler import active_run_closeout, service

    monkeypatch.setattr(active_run_closeout, "_unreadable_warned_at", {})
    monkeypatch.setattr(active_run_closeout, "_stale_checked_at", {})
    monkeypatch.setattr(active_run_closeout, "_unreadable_since", {})
    monkeypatch.setattr(active_run_closeout, "_absent_since", {})
    monkeypatch.setattr(active_run_closeout, "_last_waiting_clock_sample", None, raising=False)

    # 旧用例的显式 now 表示正常流逝，单调钟同步推进；睡眠用例另注入独立双钟。
    monotonic = [0.0]
    monkeypatch.setattr(active_run_closeout, "time", SimpleNamespace(time=time.time, monotonic=lambda: monotonic[0]))
    settle = service.settle_stale_waiting

    # LLM: 只给被测收口入口提供同速单调样本，不改传入的墙钟、原函数或断言。
    # 函数用途: 给原入口的合成墙钟配同速单调钟，不改业务结果或断言。
    def with_elapsed_clock(service, run, *, now):
        monotonic[0] = float(time.time() if now is None else now)
        return settle(service, run, now=now)

    monkeypatch.setattr(service, "settle_stale_waiting", with_elapsed_clock)


# 函数用途: 按"没有后续工作"结算要两次确认：at 时第一次看到只记下、不结算，隔一个 60 秒判定周期再确认才结算。
def _reconcile_confirmed(agent, run_id, at):
    assert agent.scheduler_service.reconcile_waiting_run(run_id, now=at) is None
    assert agent.scheduler_repository.get_active_run(run_id)["status"] == "waiting"
    return agent.scheduler_service.reconcile_waiting_run(run_id, now=at + CONFIRM)


def _lifecycle_wake(store, thread, claim):
    return store.wakes.raise_signal({"thread_id": thread.thread_id, "root_task_id": claim.run_id,
                                     "reason": "subagent_runner_finished", "urgency": "normal", "now": 1_002})


# LLM: 仅在合成 owner 存储中建立真实 ClaimStore 记录，并替换身份构造避免启动系统进程探测。
# 函数用途: 为 stale-waiting 回归准备一条可按 task/thread/scope 核对的运行租约。
def _claim_waiting_task(monkeypatch, service, run, *, claim_scope_id=""):
    from agent_py_agent.agent.conversation import store_claims

    monkeypatch.setattr(
        store_claims,
        "build_process_identity",
        lambda _pid=None: {"host_id": "test-host", "pid": 4242, "start_time": 1},
    )
    return service.conversation_store.claims.acquire({
        "thread_id": str(run["thread_id"]),
        "task_id": str(run["run_id"]),
        "claim_scope_id": claim_scope_id,
        "reason": "scheduled_job_due",
        "lease_seconds": 300,
        "now": float(run.get("waiting_since") or 1_000.0),
    })


def _history(agent):
    history, errors = agent.scheduler_repository.history(limit=10)
    assert errors == []
    return history


class TestCloseActiveRun:
    def test_unknown_tool_outcome_without_follow_up_blocks_task_and_keeps_the_job_running(self, tmp_path):
        agent, store, thread, claim = _setup(tmp_path)
        report, returned = _finish(agent, thread, claim, runtime_status="unfinished",
                                   runtime_reason="TOOL_OPERATION_OUTCOME_UNKNOWN")
        assert returned is report
        assert store.tasks.load(claim.run_id).status == "blocked"
        assert agent.scheduler_repository.get_active_run(claim.run_id) is None
        [row] = _history(agent)
        assert (row["status"], row["error_code"]) == ("failed", SCHEDULED_TASK_TOOL_OUTCOME_UNKNOWN)
        [notice] = pending_host_notices(store, thread.thread_id)
        assert (notice.source, notice.code) == (f"scheduler:{row['job_id']}", SCHEDULED_TASK_TOOL_OUTCOME_UNKNOWN)
        assert "无法确认" in notice.text and "重做" in notice.text
        [next_run] = agent.scheduler_repository.reserve_due_runs(now=NEXT_PERIOD)
        assert next_run["run_id"] != claim.run_id and next_run["job_id"] == row["job_id"]

    def test_positive_control_real_follow_up_keeps_waiting_and_blocks_next_dispatch(self, tmp_path):
        agent, store, thread, claim = _setup(tmp_path)
        _lifecycle_wake(store, thread, claim)
        report, returned = _finish(agent, thread, claim, runtime_status="unfinished",
                                   runtime_reason="TOOL_OPERATION_OUTCOME_UNKNOWN")
        assert returned is report
        assert agent.scheduler_repository.get_active_run(claim.run_id)["status"] == "waiting"
        assert store.tasks.load(claim.run_id).status == "active"
        assert pending_host_notices(store, thread.thread_id) == ()
        assert agent.scheduler_repository.reserve_due_runs(now=NEXT_PERIOD) == []

    @pytest.mark.parametrize("reason", ["REPEATED_IDENTICAL_TOOL_FAILURE", "pending_turn_input_invalidation_limit", ""])
    def test_other_unfinished_reasons_use_the_generic_code(self, tmp_path, reason):
        agent, store, thread, claim = _setup(tmp_path)
        _finish(agent, thread, claim, runtime_status="unfinished", runtime_reason=reason)
        [row] = _history(agent)
        assert (row["status"], row["error_code"]) == ("failed", SCHEDULED_TASK_UNFINISHED)
        assert store.tasks.load(claim.run_id).status == "blocked"
        assert pending_host_notices(store, thread.thread_id)[0].code == SCHEDULED_TASK_UNFINISHED

    def test_task_changed_concurrently_only_releases_the_claim(self, tmp_path):
        agent, store, thread, claim = _setup(tmp_path)
        store.tasks.update_status({"task_id": claim.run_id, "status": "completed", "now": 1_003})
        report, returned = _finish(agent, thread, claim, runtime_status="unfinished",
                                   runtime_reason="TOOL_OPERATION_OUTCOME_UNKNOWN")
        assert returned is None
        assert store.tasks.load(claim.run_id).status == "completed"
        assert _history(agent) == [] and pending_host_notices(store, thread.thread_id) == ()
        assert agent.scheduler_repository.get_active_run(claim.run_id)["claim_id"] == ""

    def test_the_wake_being_handled_is_not_its_own_follow_up(self, tmp_path):
        agent, store, thread, claim = _setup(tmp_path)
        handled = _lifecycle_wake(store, thread, claim)
        _finish(agent, thread, claim, wake_id=handled.wake_signal_id, runtime_status="unfinished",
                runtime_reason="TOOL_OPERATION_OUTCOME_UNKNOWN")
        assert store.tasks.load(claim.run_id).status == "blocked"
        assert [row["error_code"] for row in _history(agent)] == [SCHEDULED_TASK_TOOL_OUTCOME_UNKNOWN]

    def test_unreadable_task_authority_only_releases_the_claim(self, tmp_path, monkeypatch):
        agent, store, thread, claim = _setup(tmp_path)

        # 函数用途: 模拟任务权威读写失败。
        def broken(_request):
            raise OSError("task table unreadable")

        monkeypatch.setattr(store.tasks, "update_status", broken)
        scheduler = SimpleNamespace(scheduler_service=agent.scheduler_service, _wake_retry_after={})
        _report, returned = _finish(agent, thread, claim, runtime_status="unfinished",
                                    runtime_reason="TOOL_OPERATION_OUTCOME_UNKNOWN", scheduler=scheduler)
        assert returned is None
        assert _history(agent) == [] and pending_host_notices(store, thread.thread_id) == ()
        run = agent.scheduler_repository.get_active_run(claim.run_id)
        assert (run["status"], run["claim_id"]) == ("queued", "")
        # 复审 R2：释放后必须和其它释放分支一样退避 30 秒，否则磁盘满时每拍都会重新领取、再跑一整片模型。
        assert scheduler._wake_retry_after == {"wake-diag": 1_003 + 30.0}

    def test_a_successful_close_sets_no_backoff(self, tmp_path):
        agent, _store, thread, claim = _setup(tmp_path)
        scheduler = SimpleNamespace(scheduler_service=agent.scheduler_service, _wake_retry_after={})
        _finish(agent, thread, claim, runtime_status="unfinished", runtime_reason="TOOL_OPERATION_OUTCOME_UNKNOWN",
                scheduler=scheduler)
        assert scheduler._wake_retry_after == {}

    def test_service_without_follow_up_query_fails_closed_to_waiting(self, tmp_path):
        agent, store, thread, claim = _setup(tmp_path)
        agent.scheduler_service = SchedulerService(agent.scheduler_repository, conversation_store=store)
        _finish(agent, thread, claim, runtime_status="unfinished", runtime_reason="TOOL_OPERATION_OUTCOME_UNKNOWN")
        assert agent.scheduler_repository.get_active_run(claim.run_id)["status"] == "waiting"
        assert store.tasks.load(claim.run_id).status == "active"


# 复审 R1：后续工作事实读不出来时不能永远 waiting。坏记录能归属到别的任务就不计入；归属不明的按读不出处理，
# 先继续等，停满宽限期的 6 倍才结算为 SCHEDULED_TASK_FOLLOW_UP_UNREADABLE。
class TestUnreadableFollowUp:
    def _corrupt_wake(self, store, content="{truncated"):
        from agent_py_agent.tests.kept_helpers import put_kept

        bad = store.storage.wake_queue_dir / "normal" / "wake-of-another-thread.json"
        put_kept(bad, content.encode("utf-8"))

    def test_an_unattributable_corrupt_wake_waits_then_settles_at_six_grace_periods(self, tmp_path):
        agent, store, thread, claim = _setup(tmp_path)
        self._corrupt_wake(store)
        _finish(agent, thread, claim, runtime_status="unfinished", runtime_reason="TOOL_OPERATION_OUTCOME_UNKNOWN")
        waiting = agent.scheduler_repository.get_active_run(claim.run_id)
        assert waiting["status"] == "waiting" and store.tasks.load(claim.run_id).status == "active"
        since = float(waiting["waiting_since"])
        # 存量判定每个 run 最多 60 秒算一次，两次对账间隔要超过它。
        assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=since + UNREADABLE_DEADLINE - 61) is None
        assert agent.scheduler_repository.get_active_run(claim.run_id)["status"] == "waiting"
        # 读不出的限期从收口时首次观察到“只剩读不出”算起（比 waiting_since 晚几微秒）。
        assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=since + UNREADABLE_DEADLINE + 1) is not None
        [row] = _history(agent)
        assert (row["status"], row["error_code"]) == ("failed", SCHEDULED_TASK_FOLLOW_UP_UNREADABLE)
        assert store.tasks.load(claim.run_id).status == "blocked"
        assert pending_host_notices(store, thread.thread_id)[0].code == SCHEDULED_TASK_FOLLOW_UP_UNREADABLE
        assert len(agent.scheduler_repository.reserve_due_runs(now=NEXT_PERIOD)) == 1

    # 3a 转 be 的要求 1：宽限期从配置推出时，门槛和 6 倍用同一个推导值（孤儿巡查 1200 秒 → 宽限期 6000 秒）。
    def test_the_unreadable_deadline_is_six_derived_grace_periods(self, tmp_path):
        agent, store, thread, claim = _setup(tmp_path, orphan_supervision_interval_seconds=1200)
        derived = agent.scheduler_service.follow_up.grace_seconds
        assert derived == 6000.0
        self._corrupt_wake(store)
        _finish(agent, thread, claim, runtime_status="unfinished", runtime_reason="TOOL_OPERATION_OUTCOME_UNKNOWN")
        since = float(agent.scheduler_repository.get_active_run(claim.run_id)["waiting_since"])
        # 两次对账间隔超过 60 秒的判定节流。
        assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=since + 6 * derived - 61) is None
        assert agent.scheduler_repository.get_active_run(claim.run_id)["status"] == "waiting"
        assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=since + 6 * derived + 1) is not None
        assert [row["error_code"] for row in _history(agent)] == [SCHEDULED_TASK_FOLLOW_UP_UNREADABLE]

    # 要求 2：读不出的计时从“首次观察到只剩读不出”算起；中间出现会自己推进的后续工作或读全，计时从头开始。
    def test_unreadable_timing_restarts_after_a_clean_or_present_observation(self, tmp_path):
        agent, store, thread, claim = _setup(tmp_path)
        self._corrupt_wake(store)
        _finish(agent, thread, claim, runtime_status="unfinished", runtime_reason="TOOL_OPERATION_OUTCOME_UNKNOWN")
        since = float(agent.scheduler_repository.get_active_run(claim.run_id)["waiting_since"])
        wake = _lifecycle_wake(store, thread, claim)
        assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=since + 3 * GRACE) is None
        store.wakes.mark_handled(wake.wake_signal_id, now=since + 3 * GRACE)
        restart = since + 3 * GRACE + 61
        assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=restart) is None
        assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=since + UNREADABLE_DEADLINE + 1) is None
        assert agent.scheduler_repository.get_active_run(claim.run_id)["status"] == "waiting"
        assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=restart + UNREADABLE_DEADLINE) is not None
        assert [row["error_code"] for row in _history(agent)] == [SCHEDULED_TASK_FOLLOW_UP_UNREADABLE]

    # 宽限期内事实（这里是活跃 Goal）不重置读不出的计时，否则一个停摆的 Goal 加一个坏文件就会让任务永远等下去。
    def test_a_grace_bound_fact_does_not_reset_the_unreadable_timer(self, tmp_path):
        agent, store, thread, claim = _setup(tmp_path)
        store.goals.create({"thread_id": thread.thread_id, "task_id": claim.run_id, "objective": "持续推进"})
        self._corrupt_wake(store)
        _finish(agent, thread, claim, runtime_status="unfinished", runtime_reason="TOOL_OPERATION_OUTCOME_UNKNOWN")
        since = float(agent.scheduler_repository.get_active_run(claim.run_id)["waiting_since"])
        assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=since + 3 * GRACE) is None
        assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=since + UNREADABLE_DEADLINE + 1) is not None
        assert [row["error_code"] for row in _history(agent)] == [SCHEDULED_TASK_FOLLOW_UP_UNREADABLE]

    # be 复审 B 的存活变异：坏唤醒一直在（唤醒这一项一直读不出），中间出现一次别的类里会自己推进的事实（在跑的子代理），
    # 6 倍计时要从那次之后重新起算。
    def test_a_lasting_fact_of_another_family_restarts_the_unreadable_timer(self, tmp_path):
        agent, store, thread, claim = _setup(tmp_path)
        self._corrupt_wake(store)
        _finish(agent, thread, claim, runtime_status="unfinished", runtime_reason="TOOL_OPERATION_OUTCOME_UNKNOWN")
        since = float(agent.scheduler_repository.get_active_run(claim.run_id)["waiting_since"])
        child = _real_child(agent, thread, claim.run_id)
        facts = _facts(agent, thread.thread_id, claim.run_id, recent=GRACE)
        assert FOLLOW_UP_OPEN_SUBAGENTS in facts.present and facts.unreadable
        assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=since + 3 * GRACE) is None
        _end_child(agent, child.id, ended_at=since + 3 * GRACE + 1)
        restart = since + 5 * GRACE
        assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=restart) is None
        assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=since + UNREADABLE_DEADLINE + 1) is None
        assert agent.scheduler_repository.get_active_run(claim.run_id)["status"] == "waiting"
        assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=restart + UNREADABLE_DEADLINE) is not None
        assert [row["error_code"] for row in _history(agent)] == [SCHEDULED_TASK_FOLLOW_UP_UNREADABLE]

    def test_a_transient_unreadable_observation_does_not_count_once_the_read_is_clean(self, tmp_path):
        agent, store, thread, claim = _setup(tmp_path)
        self._corrupt_wake(store)
        _finish(agent, thread, claim, runtime_status="unfinished", runtime_reason="TOOL_OPERATION_OUTCOME_UNKNOWN")
        since = float(agent.scheduler_repository.get_active_run(claim.run_id)["waiting_since"])
        from agent_py_agent.agent.user_space import kept_files

        kept_files.remove(store.storage.wake_queue_dir / "normal" / "wake-of-another-thread.json", missing_ok=True)
        assert _reconcile_confirmed(agent, claim.run_id, since + GRACE) is not None
        assert [row["error_code"] for row in _history(agent)] == [SCHEDULED_TASK_WAITING_WITHOUT_FOLLOW_UP]

    def test_a_present_wake_is_not_hidden_by_a_corrupt_one_even_after_six_grace_periods(self, tmp_path):
        agent, store, thread, claim = _setup(tmp_path)
        _lifecycle_wake(store, thread, claim)
        _finish(agent, thread, claim, runtime_status="unfinished", runtime_reason="TOOL_OPERATION_OUTCOME_UNKNOWN")
        self._corrupt_wake(store)
        since = float(agent.scheduler_repository.get_active_run(claim.run_id)["waiting_since"])
        assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=since + UNREADABLE_DEADLINE) is None
        assert agent.scheduler_repository.get_active_run(claim.run_id)["status"] == "waiting"
        assert store.tasks.load(claim.run_id).status == "active"

    def test_a_corrupt_wake_of_another_task_does_not_hold_this_task(self, tmp_path):
        agent, store, thread, claim = _setup(tmp_path)
        self._corrupt_wake(store, '{"root_task_id": "another-task", "thread_id": "t", "wake_signal_id": "w", "created_at": "x"}')
        _finish(agent, thread, claim, runtime_status="unfinished", runtime_reason="TOOL_OPERATION_OUTCOME_UNKNOWN")
        [row] = _history(agent)
        assert (row["status"], row["error_code"]) == ("failed", SCHEDULED_TASK_TOOL_OUTCOME_UNKNOWN)

    def test_a_real_follow_up_still_wins_over_an_unreadable_item(self, tmp_path):
        agent, store, thread, claim = _setup(tmp_path)
        self._corrupt_wake(store)
        _finish(agent, thread, claim, runtime_status="unfinished", runtime_reason="TOOL_OPERATION_OUTCOME_UNKNOWN")
        since = float(agent.scheduler_repository.get_active_run(claim.run_id)["waiting_since"])
        _lifecycle_wake(store, thread, claim)
        assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=since + 10 * UNREADABLE_DEADLINE) is None
        assert agent.scheduler_repository.get_active_run(claim.run_id)["status"] == "waiting"

    def test_unreadable_items_are_logged_with_their_codes_once_per_interval(self, tmp_path, monkeypatch, caplog):
        from agent_py_agent.agent.scheduler import active_run_closeout

        monkeypatch.setattr(active_run_closeout, "_unreadable_warned_at", {})
        agent, store, thread, claim = _setup(tmp_path)
        self._corrupt_wake(store)
        caplog.set_level("WARNING", logger=active_run_closeout.__name__)
        _finish(agent, thread, claim, runtime_status="unfinished", runtime_reason="TOOL_OPERATION_OUTCOME_UNKNOWN")
        since = float(agent.scheduler_repository.get_active_run(claim.run_id)["waiting_since"])
        logged = []
        for offset in (GRACE, GRACE + 1, GRACE + 2, 2 * GRACE + 1):
            agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=since + offset)
            logged.append(len([r for r in caplog.records if getattr(r, "event", "") == "scheduler_follow_up_unreadable"]))
        # 收口时一条；满宽限期的对账再一条；之后同一节流窗口里的两次不打；过了窗口再一条。
        assert logged == [2, 2, 2, 3]
        records = [r for r in caplog.records if getattr(r, "event", "") == "scheduler_follow_up_unreadable"]
        assert {record.run_id for record in records} == {claim.run_id}
        assert records[0].unreadable == [{"item": FOLLOW_UP_PENDING_WAKES, "error_code": "data_parse:JSONDecodeError"}]


def test_follow_up_unreadable_code_is_registered_for_manual_review():
    from agent_py_agent.agent.contracts.error_taxonomy import ERROR_CONTRACTS
    from agent_py_agent.agent.contracts.recovery import RecoveryAction

    contract = ERROR_CONTRACTS[SCHEDULED_TASK_FOLLOW_UP_UNREADABLE]
    assert (contract.code, contract.retryable) == (SCHEDULED_TASK_FOLLOW_UP_UNREADABLE, False)
    assert contract.recommended_action == RecoveryAction.MANUAL_REVIEW.value


# LLM: 两个 stale-waiting 用例组共用同一套真实调度/会话夹具，只创建待对账 run，不改变生产状态判断。
# 类用途: 集中构造等待中的 scheduler run，供执行者与时间边界测试复用。
class _StaleWaitingRunFixture:
    # LLM: 创建真实存储里的等待 run，并返回其 TaskLink 身份与首次等待时间。
    # 函数用途: 为 stale-waiting 结算和执行者核验用例准备统一现场。
    def _parked(self, tmp_path):
        agent, store, thread, claim = _setup(tmp_path)
        wake = _lifecycle_wake(store, thread, claim)
        _finish(agent, thread, claim, runtime_status="unfinished", runtime_reason="TOOL_OPERATION_OUTCOME_UNKNOWN")
        waiting = agent.scheduler_repository.get_active_run(claim.run_id)
        assert waiting["status"] == "waiting"
        return agent, store, thread, claim, wake, float(waiting["waiting_since"])


class TestStaleWaitingExecutorClaims(_StaleWaitingRunFixture):

    @pytest.mark.parametrize("execution_state", [True, None])
    def test_cold_start_live_or_unverifiable_claim_keeps_stale_run_waiting(
        self, tmp_path, monkeypatch, execution_state,
    ):
        from agent_py_agent.agent.gateway_parts import daemon_metadata
        from agent_py_agent.agent.scheduler import active_run_closeout

        agent, store, _thread, claim, wake, since = self._parked(tmp_path)
        store.wakes.mark_handled(wake.wake_signal_id, now=since)
        run = agent.scheduler_repository.get_active_run(claim.run_id)
        assert active_run_closeout._last_waiting_clock_sample is None
        record = _claim_waiting_task(monkeypatch, agent.scheduler_service, run)
        assert record["status"] == "running"
        monkeypatch.setattr(
            daemon_metadata, "process_identity_is_live", lambda _identity: execution_state,
        )

        for at in (since + GRACE, since + GRACE + CONFIRM):
            assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=at) is None
        assert agent.scheduler_repository.get_active_run(claim.run_id)["status"] == "waiting"
        assert store.tasks.load(claim.run_id).status == "active"
        assert _history(agent) == []

    def test_detached_claim_in_exact_task_lane_keeps_stale_run_waiting(
        self, tmp_path, monkeypatch,
    ):
        from agent_py_agent.agent.conversation.run_claim import detached_task_claim_scope_id
        from agent_py_agent.agent.gateway_parts import daemon_metadata

        agent, store, thread, claim, wake, since = self._parked(tmp_path)
        store.wakes.mark_handled(wake.wake_signal_id, now=since)
        store.tasks.bind({
            "thread_id": thread.thread_id, "task_id": claim.run_id, "status": "active",
            "work_kind": "audit", "work_name": "slp4-test", "cancellation_scope": "detached",
            "context_anchor_message_id": "", "now": since,
        })
        run = agent.scheduler_repository.get_active_run(claim.run_id)
        scope = detached_task_claim_scope_id(thread.thread_id, claim.run_id)
        assert _claim_waiting_task(
            monkeypatch, agent.scheduler_service, run, claim_scope_id=scope,
        )["status"] == "running"
        monkeypatch.setattr(daemon_metadata, "process_identity_is_live", lambda _identity: True)

        for at in (since + GRACE, since + GRACE + CONFIRM):
            assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=at) is None
        assert agent.scheduler_repository.get_active_run(claim.run_id)["status"] == "waiting"
        assert store.tasks.load(claim.run_id).status == "active"

    def test_dead_executor_in_exact_claim_lane_allows_stale_settlement(self, tmp_path, monkeypatch):
        from agent_py_agent.agent.gateway_parts import daemon_metadata

        agent, store, _thread, claim, wake, since = self._parked(tmp_path)
        store.wakes.mark_handled(wake.wake_signal_id, now=since)
        run = agent.scheduler_repository.get_active_run(claim.run_id)
        record = _claim_waiting_task(monkeypatch, agent.scheduler_service, run)
        assert record["thread_id"] == run["thread_id"]
        assert record["task_id"] == run["run_id"]
        assert record["claim_scope_id"] == run["thread_id"]
        monkeypatch.setattr(daemon_metadata, "process_identity_is_live", lambda _identity: False)

        assert _reconcile_confirmed(agent, claim.run_id, since + GRACE) is not None
        assert store.tasks.load(claim.run_id).status == "blocked"
        assert _history(agent)[0]["error_code"] == SCHEDULED_TASK_WAITING_WITHOUT_FOLLOW_UP

    def test_unrelated_shared_claim_does_not_hold_stale_run(self, tmp_path, monkeypatch):
        from agent_py_agent.agent.gateway_parts import daemon_metadata

        agent, store, _thread, claim, wake, since = self._parked(tmp_path)
        store.wakes.mark_handled(wake.wake_signal_id, now=since)
        run = dict(agent.scheduler_repository.get_active_run(claim.run_id))
        run["run_id"] = "unrelated-task"
        assert _claim_waiting_task(monkeypatch, agent.scheduler_service, run)["status"] == "running"
        monkeypatch.setattr(daemon_metadata, "process_identity_is_live", lambda _identity: True)

        assert _reconcile_confirmed(agent, claim.run_id, since + GRACE) is not None
        assert store.tasks.load(claim.run_id).status == "blocked"

    def test_dead_running_claim_without_exact_scope_keeps_stale_run_waiting(
        self, tmp_path, monkeypatch,
    ):
        from agent_py_agent.agent.gateway_parts import daemon_metadata

        agent, store, _thread, claim, wake, since = self._parked(tmp_path)
        store.wakes.mark_handled(wake.wake_signal_id, now=since)
        run = agent.scheduler_repository.get_active_run(claim.run_id)
        _claim_waiting_task(monkeypatch, agent.scheduler_service, run)
        original_load = store.claims.load_report

        # LLM: 保留真实 claim 文件，只模拟它缺少车道归属字段的结构化读取结果。
        # 函数用途: 验证不完整 scope 不能作为“执行者已死亡”的证明。
        def missing_scope(thread_id, *, claim_scope_id=""):
            record, error = original_load(thread_id, claim_scope_id=claim_scope_id)
            return {key: value for key, value in record.items() if key != "claim_scope_id"}, error

        monkeypatch.setattr(store.claims, "load_report", missing_scope)
        monkeypatch.setattr(daemon_metadata, "process_identity_is_live", lambda _identity: False)

        for at in (since + GRACE, since + GRACE + CONFIRM):
            assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=at) is None
        assert agent.scheduler_repository.get_active_run(claim.run_id)["status"] == "waiting"
        assert store.tasks.load(claim.run_id).status == "active"
        assert _history(agent) == []

    def test_unreadable_claim_report_keeps_stale_run_waiting(self, tmp_path, monkeypatch):
        agent, store, _thread, claim, wake, since = self._parked(tmp_path)
        store.wakes.mark_handled(wake.wake_signal_id, now=since)
        monkeypatch.setattr(
            store.claims, "load_report",
            lambda _thread_id, *, claim_scope_id="": ({}, {"error_code": "data_parse:JSONDecodeError"}),
        )

        for at in (since + GRACE, since + GRACE + CONFIRM):
            assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=at) is None
        assert agent.scheduler_repository.get_active_run(claim.run_id)["status"] == "waiting"
        assert store.tasks.load(claim.run_id).status == "active"
        assert _history(agent) == []

    def test_unknown_task_link_scope_keeps_stale_run_waiting(self, tmp_path, monkeypatch):
        agent, store, _thread, claim, wake, since = self._parked(tmp_path)
        store.wakes.mark_handled(wake.wake_signal_id, now=since)
        original_load = store.tasks.load_report

        # LLM: TaskStore 的真实读取仍负责身份和错误，替身只暴露不合法的空 scope 字段。
        # 函数用途: 防止未知任务车道被当成共享前台车道而清算。
        def empty_scope(task_id):
            link, error = original_load(task_id)
            return (replace(link, cancellation_scope="") if link else None), error

        monkeypatch.setattr(store.tasks, "load_report", empty_scope)

        for at in (since + GRACE, since + GRACE + CONFIRM):
            assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=at) is None
        assert agent.scheduler_repository.get_active_run(claim.run_id)["status"] == "waiting"
        assert store.tasks.load(claim.run_id).status == "active"
        assert _history(agent) == []

    @pytest.mark.parametrize("missing_field", ["thread_id", "task_id", "claim_scope_id", "claim_id"])
    def test_terminal_claim_without_exact_identity_keeps_stale_run_waiting(
        self, tmp_path, monkeypatch, missing_field,
    ):
        agent, store, _thread, claim, wake, since = self._parked(tmp_path)
        store.wakes.mark_handled(wake.wake_signal_id, now=since)
        run = agent.scheduler_repository.get_active_run(claim.run_id)
        record = dict(_claim_waiting_task(monkeypatch, agent.scheduler_service, run))
        record["status"] = "finished"
        record.pop(missing_field)
        monkeypatch.setattr(
            store.claims, "load_report",
            lambda _thread_id, *, claim_scope_id="": (record, None),
        )

        for at in (since + GRACE, since + GRACE + CONFIRM):
            assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=at) is None
        assert agent.scheduler_repository.get_active_run(claim.run_id)["status"] == "waiting"
        assert store.tasks.load(claim.run_id).status == "active"
        assert _history(agent) == []

class TestStaleWaitingConfirmation(_StaleWaitingRunFixture):
    def test_new_follow_up_between_missing_confirmations_restarts_confirmation(self, tmp_path):
        from agent_py_agent.agent.scheduler import active_run_closeout

        agent, store, thread, claim, wake, since = self._parked(tmp_path)
        store.wakes.mark_handled(wake.wake_signal_id, now=since)
        first_check = since + GRACE
        assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=first_check) is None
        assert active_run_closeout._absent_since[claim.run_id] == first_check

        _lifecycle_wake(store, thread, claim)
        assert agent.scheduler_service.reconcile_waiting_run(
            claim.run_id, now=first_check + CONFIRM,
        ) is None
        assert agent.scheduler_repository.get_active_run(claim.run_id)["status"] == "waiting"
        assert store.tasks.load(claim.run_id).status == "active"
        assert claim.run_id not in active_run_closeout._absent_since
        assert _history(agent) == []

    def test_concurrent_terminal_task_transition_wins_stale_block_cas(self, tmp_path, monkeypatch):
        from agent_py_agent.agent.scheduler import active_run_closeout

        agent, store, _thread, claim, wake, since = self._parked(tmp_path)
        store.wakes.mark_handled(wake.wake_signal_id, now=since)
        original_follow_up = active_run_closeout._follow_up
        follow_up_calls = [0]

        # LLM: 在第二次结构化事实读取后模拟另一执行者先提交 TaskLink 终态。
        # 函数用途: 验证 stale 结算的 active→blocked CAS 不会覆盖并发完成。
        def transition_after_follow_up(service, run, ignored, *, now):
            facts = original_follow_up(service, run, ignored, now=now)
            follow_up_calls[0] += 1
            if follow_up_calls[0] == 2:
                store.tasks.update_status({
                    "task_id": claim.run_id, "status": "completed",
                    "expected_status": "active", "now": now,
                })
            return facts

        monkeypatch.setattr(active_run_closeout, "_follow_up", transition_after_follow_up)
        first_check = since + GRACE
        assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=first_check) is None
        assert agent.scheduler_service.reconcile_waiting_run(
            claim.run_id, now=first_check + CONFIRM,
        ) is None
        assert store.tasks.load(claim.run_id).status == "completed"
        assert agent.scheduler_repository.get_active_run(claim.run_id)["status"] == "waiting"
        assert _history(agent) == []

        assert agent.scheduler_service.reconcile_waiting_run(
            claim.run_id, now=first_check + CONFIRM + 1,
        ) is not None
        assert _history(agent)[0]["status"] == "done"

    def test_resume_restarts_the_missing_confirmation_interval(self, tmp_path, monkeypatch):
        from agent_py_agent.agent.scheduler import active_run_closeout

        agent, store, _thread, claim, wake, since = self._parked(tmp_path)
        store.wakes.mark_handled(wake.wake_signal_id, now=since)
        wall, monotonic = [since + GRACE], [10.0]
        monkeypatch.setattr(
            active_run_closeout, "time",
            SimpleNamespace(time=lambda: wall[0], monotonic=lambda: monotonic[0]),
        )
        assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=wall[0]) is None
        wall[0] += 2 * GRACE  # 模拟墙钟跨过暂停；单调钟没有前进。
        assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=wall[0]) is None
        assert active_run_closeout._absent_since[claim.run_id] == wall[0]
        wall[0] += CONFIRM - 1
        monotonic[0] += CONFIRM - 1
        assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=wall[0]) is None
        assert agent.scheduler_repository.get_active_run(claim.run_id)["status"] == "waiting"
        wall[0] += 1
        monotonic[0] += 1

        assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=wall[0]) is not None
        assert _history(agent)[0]["error_code"] == SCHEDULED_TASK_WAITING_WITHOUT_FOLLOW_UP

    def test_waiting_without_follow_up_is_settled_after_the_grace_period(self, tmp_path):
        agent, store, thread, claim, wake, since = self._parked(tmp_path)
        store.wakes.mark_handled(wake.wake_signal_id, now=since)
        assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=since + GRACE - 1) is None
        assert agent.scheduler_repository.get_active_run(claim.run_id)["status"] == "waiting"
        assert agent.scheduler_service.reconcile_waiting_runs(now=since + GRACE) == []
        assert agent.scheduler_service.reconcile_waiting_runs(now=since + GRACE + CONFIRM) == [claim.run_id]
        [row] = _history(agent)
        assert (row["status"], row["error_code"]) == ("failed", SCHEDULED_TASK_WAITING_WITHOUT_FOLLOW_UP)
        assert store.tasks.load(claim.run_id).status == "blocked"
        assert pending_host_notices(store, thread.thread_id)[0].code == SCHEDULED_TASK_WAITING_WITHOUT_FOLLOW_UP
        assert len(agent.scheduler_repository.reserve_due_runs(now=NEXT_PERIOD)) == 1

    def test_waiting_with_follow_up_stays_even_after_the_grace_period(self, tmp_path):
        agent, store, thread, claim, _wake, since = self._parked(tmp_path)
        assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=since + 10 * GRACE) is None
        assert agent.scheduler_repository.get_active_run(claim.run_id)["status"] == "waiting"
        assert store.tasks.load(claim.run_id).status == "active"

    def test_waiting_run_whose_task_was_blocked_settles_as_blocked(self, tmp_path):
        agent, store, thread, claim, _wake, since = self._parked(tmp_path)
        store.tasks.update_status({"task_id": claim.run_id, "status": "blocked", "now": since})
        assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=since + 1) is not None
        [row] = _history(agent)
        assert (row["status"], row["error_code"]) == ("failed", "SCHEDULED_TASK_BLOCKED")

    def test_blocked_maps_to_a_failed_run(self):
        assert scheduler_terminal_status_for_task("blocked") == "failed"
        assert scheduler_terminal_status_for_task("active") is None


# 函数用途: 组装一个只带任务判定所需属性的 agent：真实会话存储，子代理与进程查询按参数替身。
def _fact_agent(tmp_path, *, runs=(), statuses=None):
    agent = SimpleAgent(AgentConfig(enable_tools=False, memory_path="memory.jsonl"), tmp_path)
    store = agent.conversation_store
    thread = store.threads.get_or_create({
        "canonical_user_id": "u", "channel": "internal", "channel_conversation_id": "t",
        "channel_user_id": "u", "now": 1.0,
    })
    store.tasks.bind({"thread_id": thread.thread_id, "task_id": "task-1", "goal": "g", "now": 1.0})
    agent.subagent_run_ids_for_request = lambda task_id: list(runs)
    records = [SimpleNamespace(id=run, status=(statuses or {}).get(run, "running"), parent_id="", attributes={},
                               ended_at=0.0, updated_at=0.0) for run in runs]
    agent.subagents = SimpleNamespace(
        list_runs=lambda: list(records),
        list_runs_by_ids_report=lambda ids: SimpleNamespace(runs=[r for r in records if r.id in ids], load_errors=[]),
        load=lambda run_id: (_ for _ in ()).throw(FileNotFoundError(run_id)))
    return agent, store, thread


class TestFollowUpFacts:
    def test_a_quiet_task_has_no_facts(self, tmp_path):
        agent, _store, thread = _fact_agent(tmp_path)
        assert _facts(agent, thread.thread_id, "task-1") == FollowUpFacts()

    def test_active_goal_counts_but_a_blocked_goal_does_not(self, tmp_path):
        agent, store, thread = _fact_agent(tmp_path)
        goal = store.goals.create({"thread_id": thread.thread_id, "task_id": "task-1", "objective": "持续推进"})
        assert FOLLOW_UP_ACTIVE_GOAL in _facts(agent, thread.thread_id, "task-1").present
        store.goals.update({"thread_id": thread.thread_id, "goal_id": goal.goal_id, "status": "blocked"})
        assert FOLLOW_UP_ACTIVE_GOAL not in _facts(agent, thread.thread_id, "task-1").present

    def test_pending_guidance_for_the_task_counts(self, tmp_path):
        agent, store, thread = _fact_agent(tmp_path)
        store.guidance.append({"target_type": "task", "target_id": "task-1", "message": "继续", "now": 2.0})
        assert _facts(agent, thread.thread_id, "task-1") == FollowUpFacts((FOLLOW_UP_PENDING_GUIDANCE,))

    def test_open_subagents_count_but_ended_ones_do_not(self, tmp_path):
        agent, _store, thread = _fact_agent(tmp_path, runs=("child-1",))
        assert _facts(agent, thread.thread_id, "task-1") == FollowUpFacts((FOLLOW_UP_OPEN_SUBAGENTS,))
        ended, _store2, thread2 = _fact_agent(tmp_path / "ended", runs=("child-1",), statuses={"child-1": "DONE"})
        assert _facts(ended, thread2.thread_id, "task-1") == FollowUpFacts()

    def test_pending_wakes_count_except_the_trigger_and_ignored_ids(self, tmp_path):
        agent, store, thread = _fact_agent(tmp_path)
        trigger = store.wakes.raise_signal({"thread_id": thread.thread_id, "root_task_id": "task-1",
                                            "reason": "scheduled_job_due", "now": 2.0})
        assert _facts(agent, thread.thread_id, "task-1") == FollowUpFacts()
        lifecycle = store.wakes.raise_signal({"thread_id": thread.thread_id, "root_task_id": "task-1",
                                              "reason": "managed_process_exited", "now": 3.0})
        assert _facts(agent, thread.thread_id, "task-1") == FollowUpFacts((FOLLOW_UP_PENDING_WAKES,))
        ignored = (lifecycle.wake_signal_id, trigger.wake_signal_id)
        assert _facts(agent, thread.thread_id, "task-1", ignored=ignored) == FollowUpFacts()
        assert _facts(agent, thread.thread_id, "task-2") == FollowUpFacts()

    def test_pending_process_completion_counts(self, tmp_path, monkeypatch):
        from agent_py_agent.agent.conversation import process_events

        agent, _store, thread = _fact_agent(tmp_path)
        monkeypatch.setattr(process_events, "task_has_pending_process_completion", lambda _agent, task: task == "task-1")
        assert _facts(agent, thread.thread_id, "task-1") == FollowUpFacts((FOLLOW_UP_PENDING_PROCESS,))

    def test_enabled_progress_policy_counts(self, tmp_path):
        agent, store, thread = _fact_agent(tmp_path)
        store.progress.create({"thread_id": thread.thread_id, "task_id": "task-1", "interval_seconds": 60,
                               "route_channel": "internal", "route_target": "t", "now": 2.0})
        assert _facts(agent, thread.thread_id, "task-1") == FollowUpFacts((FOLLOW_UP_ENABLED_POLICY,))

    def test_a_policy_for_another_task_does_not_count(self, tmp_path):
        agent, store, thread = _fact_agent(tmp_path)
        store.progress.create({"thread_id": thread.thread_id, "task_id": "task-2", "interval_seconds": 60,
                               "route_channel": "internal", "route_target": "t", "now": 2.0})
        assert _facts(agent, thread.thread_id, "task-1") == FollowUpFacts()

    def test_unreadable_progress_policies_fail_closed(self, tmp_path, monkeypatch):
        agent, store, thread = _fact_agent(tmp_path)
        monkeypatch.setattr(store.progress, "list_report", lambda **_kwargs: ([], [BROKEN_REPORT]))
        assert _facts(agent, thread.thread_id, "task-1") == FollowUpFacts(
            unreadable=((FOLLOW_UP_ENABLED_POLICY, BROKEN_CODE),))

    def test_an_unreadable_source_fails_closed(self, tmp_path, monkeypatch):
        agent, store, thread = _fact_agent(tmp_path)
        monkeypatch.setattr(store.wakes, "pending_report", lambda **_kwargs: ([], [BROKEN_REPORT]))
        assert _facts(agent, thread.thread_id, "task-1") == FollowUpFacts(
            unreadable=((FOLLOW_UP_PENDING_WAKES, BROKEN_CODE),))

    def test_a_failing_subagent_read_is_unreadable_not_an_open_subagent(self, tmp_path):
        agent, _store, thread = _fact_agent(tmp_path, runs=("child-1",))

        # 函数用途: 模拟子代理目录整体读不出来。
        def broken():
            raise OSError("subagent workspace unreadable")

        agent.subagents = SimpleNamespace(list_runs_by_ids_report=lambda _ids: broken())
        facts = _facts(agent, thread.thread_id, "task-1")
        assert facts.present == () and facts.unreadable[0][0] == FOLLOW_UP_OPEN_SUBAGENTS
        assert facts.unreadable[0][1].endswith(":OSError")

    # 拆出会抛错的版本后，会话任务收尾用的原判据行为不变：读失败仍 fail closed 当成还有子代理。
    # 要求 3：血缘里有、记录却缺失的子代理记为读不出（受限期和告警约束），不再被当成“还有子代理在跑”。
    def test_a_lineage_run_without_a_record_is_unreadable_not_open(self, tmp_path):
        agent, _store, thread, claim = _setup(tmp_path)
        agent.subagent_run_ids_for_request = lambda _task_id: ["ghost-run"]
        facts = _facts(agent, thread.thread_id, claim.run_id)
        assert FOLLOW_UP_OPEN_SUBAGENTS not in facts.present
        assert {item for item, _code in facts.unreadable} == {FOLLOW_UP_OPEN_SUBAGENTS, FOLLOW_UP_UNSETTLED_SUBAGENT}
        assert all(code.endswith(":FileNotFoundError") for _item, code in facts.unreadable)

    def test_task_closeout_check_still_fails_closed_while_the_strict_one_raises(self, tmp_path):
        from agent_py_agent.agent.conversation.task_promotion import (
            _conversation_task_has_open_subagents,
            conversation_task_open_subagents_or_raise,
        )

        agent, _store, _thread = _fact_agent(tmp_path, runs=("child-1",))

        # 函数用途: 模拟子代理目录整体读不出来。
        def broken():
            raise OSError("subagent workspace unreadable")

        agent.subagents = SimpleNamespace(list_runs_by_ids_report=lambda _ids: broken())
        assert _conversation_task_has_open_subagents(agent, "task-1") is True
        with pytest.raises(OSError):
            conversation_task_open_subagents_or_raise(agent, "task-1")

    def test_one_unreadable_item_does_not_hide_the_others(self, tmp_path, monkeypatch):
        agent, store, thread = _fact_agent(tmp_path)
        store.guidance.append({"target_type": "task", "target_id": "task-1", "message": "继续", "now": 2.0})
        monkeypatch.setattr(store.wakes, "pending_report", lambda **_kwargs: ([], [BROKEN_REPORT]))
        assert _facts(agent, thread.thread_id, "task-1") == FollowUpFacts(
            (FOLLOW_UP_PENDING_GUIDANCE,), ((FOLLOW_UP_PENDING_WAKES, BROKEN_CODE),))

    def test_missing_store_or_task_fails_closed(self, tmp_path):
        missing = FollowUpFacts(unreadable=((FOLLOW_UP_TASK_UNAVAILABLE, "state:missing_store_or_task"),))
        assert _facts(SimpleNamespace(), "t", "task-1") == missing
        agent, _store, thread = _fact_agent(tmp_path)
        assert _facts(agent, thread.thread_id, " ") == missing


# 唤醒、进度策略读的是 owner 全量数据：坏记录能解析出属于别的任务就不计入，解析不出或属于本任务的仍记为读不出。
class TestUnreadableScoping:
    @pytest.mark.parametrize(("content", "counted"), [
        ("{truncated", True),
        ('{"root_task_id": "task-1", "thread_id": "t", "wake_signal_id": "w", "created_at": "x"}', True),
        ('{"root_task_id": "another-task", "thread_id": "t", "wake_signal_id": "w", "created_at": "x"}', False),
    ], ids=["unparseable", "this-task", "another-task"])
    def test_corrupt_wake_counts_only_when_it_may_belong_to_the_task(self, tmp_path, content, counted):
        from agent_py_agent.tests.kept_helpers import put_kept

        agent, store, thread = _fact_agent(tmp_path)
        bad = store.storage.wake_queue_dir / "normal" / "wake-broken.json"
        put_kept(bad, content.encode("utf-8"))
        facts = _facts(agent, thread.thread_id, "task-1")
        assert [item for item, _code in facts.unreadable] == ([FOLLOW_UP_PENDING_WAKES] if counted else [])

    # be 复审 P2：同类坏记录（无法归属）不能遮住本任务确认存在的唤醒或进度策略。
    @pytest.mark.parametrize("source", ["wakes", "policies"])
    def test_a_confirmed_match_wins_over_an_unattributable_corrupt_record(self, tmp_path, source):
        from agent_py_agent.tests.kept_helpers import put_kept

        agent, store, thread = _fact_agent(tmp_path)
        if source == "wakes":
            store.wakes.raise_signal({"thread_id": thread.thread_id, "root_task_id": "task-1",
                                      "reason": "managed_process_exited", "now": 3.0})
            bad, expected = store.storage.wake_queue_dir / "normal" / "wake-broken.json", FOLLOW_UP_PENDING_WAKES
            put_kept(bad, b"{truncated")
        else:
            store.progress.create({"thread_id": thread.thread_id, "task_id": "task-1", "interval_seconds": 60,
                                   "route_channel": "internal", "route_target": "t", "now": 2.0})
            bad, expected = store.storage.policies_dir / "policy-broken.json", FOLLOW_UP_ENABLED_POLICY
            bad.parent.mkdir(parents=True, exist_ok=True)
            bad.write_text("{truncated", encoding="utf-8")
        assert _facts(agent, thread.thread_id, "task-1") == FollowUpFacts((expected,))

    # 本任务血缘子代理的完成唤醒坏了：它的 root_task_id 是子代理树的根，不能据此判成别处的，仍记读不出；别的子代理的不计入。
    # 同样带着子代理 id、但不是完成唤醒去重键（前缀不同）的坏唤醒，不算。
    @pytest.mark.parametrize(("key_owner", "counted"), [("child", True), ("stranger", False), ("other-kind", False)])
    def test_a_corrupt_finished_wake_of_a_lineage_child_counts(self, tmp_path, key_owner, counted):
        from agent_py_agent.tests.kept_helpers import put_kept

        agent, store, thread, claim = _setup(tmp_path)
        child = _real_child(agent, thread, claim.run_id)
        run_id = child.id if key_owner != "stranger" else "stranger-run"
        prefix = "process-completed:" if key_owner == "other-kind" else "subagent-finished:"
        bad = store.storage.wake_queue_dir / "normal" / "wake-broken.json"
        put_kept(bad, json.dumps({"root_task_id": "main", "thread_id": thread.thread_id, "wake_signal_id": "w",
                                  "dedupe_key": f"{prefix}{run_id}:DONE", "created_at": "x"}).encode("utf-8"))
        facts = _facts(agent, thread.thread_id, claim.run_id)
        assert (FOLLOW_UP_PENDING_WAKES in {item for item, _code in facts.unreadable}) is counted

    @pytest.mark.parametrize(("task_id", "counted"), [("task-1", True), ("another-task", False)])
    def test_corrupt_policy_counts_only_when_it_may_belong_to_the_task(self, tmp_path, task_id, counted):
        agent, store, thread = _fact_agent(tmp_path)
        bad = store.storage.policies_dir / "policy-broken.json"
        bad.parent.mkdir(parents=True, exist_ok=True)
        bad.write_text(json.dumps({"task_id": task_id, "next_due_at": "x"}), encoding="utf-8")
        facts = _facts(agent, thread.thread_id, "task-1")
        assert [item for item, _code in facts.unreadable] == ([FOLLOW_UP_ENABLED_POLICY] if counted else [])


# 函数用途: 用正式入口建一个真实子代理记录，血缘挂在给定会话任务上（attrs.conversation_task_id），不启动 runner。
def _real_child(agent, thread, task_id, *, parent_id="main"):
    return agent.subagents.create_run(
        goal="定时片里派出的子任务", thought="测试", plan=["读取资料"], parent_id=parent_id, root_id="main",
        attributes={"conversation_task_id": task_id, "conversation_thread_id": thread.thread_id})


# 函数用途: 把子代理记录直接改成给定终态，模拟 runner 已落终态、完成唤醒还没发布。
def _end_child(agent, child_id, status="DONE", *, ended_at):
    child = agent.subagents.load(child_id)
    child.status, child.ended_at = status, ended_at
    agent.subagents.save(child)
    return child


# be 复审 S1/S2/S5：子代理已终态、完成结果还没交回父级也算后续工作；用真实子代理记录和真实血缘验证。
class TestSubagentCompletion:
    def test_real_lineage_running_child_waits_then_the_run_settles_when_the_child_is_done(self, tmp_path):
        agent, store, thread, claim = _setup(tmp_path)
        child = _real_child(agent, thread, claim.run_id)
        assert child.id in agent.subagent_run_ids_for_request(claim.run_id)
        _finish(agent, thread, claim, runtime_status="unfinished", runtime_reason="TOOL_OPERATION_OUTCOME_UNKNOWN")
        since = float(agent.scheduler_repository.get_active_run(claim.run_id)["waiting_since"])
        assert agent.scheduler_repository.get_active_run(claim.run_id)["status"] == "waiting"
        # 子代理结束、完成唤醒已发布但还没处理：过了宽限期仍然等。
        _end_child(agent, child.id, ended_at=since + 10)
        wake = store.wakes.raise_signal({"thread_id": thread.thread_id, "root_task_id": "main",
                                         "reason": "subagent_runner_finished", "now": since + 11,
                                         "dedupe_key": f"subagent-finished:{child.id}:DONE:attempt-1"})
        assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=since + 2 * GRACE) is None
        assert agent.scheduler_repository.get_active_run(claim.run_id)["status"] == "waiting"
        # 完成唤醒被处理、父任务据此收尾：对账按终态结算。
        store.wakes.mark_handled(wake.wake_signal_id, now=since + 3 * GRACE)
        store.tasks.update_status({"task_id": claim.run_id, "status": "completed", "now": since + 3 * GRACE})
        assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=since + 4 * GRACE) is not None
        assert [(row["status"], row["error_code"]) for row in _history(agent)] == [("done", "")]

    def test_a_child_that_just_ended_keeps_the_run_waiting_at_close(self, tmp_path):
        agent, store, thread, claim = _setup(tmp_path)
        child = _real_child(agent, thread, claim.run_id)
        _end_child(agent, child.id, ended_at=time.time())
        _finish(agent, thread, claim, runtime_status="unfinished", runtime_reason="TOOL_OPERATION_OUTCOME_UNKNOWN")
        assert agent.scheduler_repository.get_active_run(claim.run_id)["status"] == "waiting"
        assert store.tasks.load(claim.run_id).status == "active"

    def test_facts_for_a_finished_child(self, tmp_path):
        from agent_py_agent.agent.subagents.services.runtime_closeout import (
            RUNTIME_CLOSEOUT_ATTR,
            RUNTIME_CLOSEOUT_SCHEMA,
        )

        agent, store, thread, claim = _setup(tmp_path)
        child = _end_child(agent, _real_child(agent, thread, claim.run_id).id, ended_at=1_000.0)

        # 函数用途: 在给定时刻判定“已终态子代理的完成结果还没交回父级”是否成立。
        def present(now):
            return FOLLOW_UP_UNSETTLED_SUBAGENT in _facts(agent, thread.thread_id, claim.run_id, now=now,
                                                          recent=GRACE).present

        assert present(1_000.0 + GRACE - 1) and not present(1_000.0 + GRACE + 1)
        wake = store.wakes.raise_signal({"thread_id": thread.thread_id, "root_task_id": "main",
                                         "reason": "subagent_runner_finished", "now": 1_001.0,
                                         "dedupe_key": f"subagent-finished:{child.id}:DONE"})
        assert present(1_000.0 + 10 * GRACE)
        store.wakes.mark_handled(wake.wake_signal_id, now=1_002.0)
        assert not present(1_000.0 + 10 * GRACE)
        for delivery, expected in (("pending", True), ("delivered", False)):
            child.attributes = {**child.attributes, RUNTIME_CLOSEOUT_ATTR: {
                "schema_version": RUNTIME_CLOSEOUT_SCHEMA, "delivery": delivery}}
            agent.subagents.save(child)
            assert present(1_000.0 + 10 * GRACE) is expected

    # 对账时刻要一路传到“刚终态”窗口：子代理早就结束、唤醒也处理完了，过了宽限期的对账就不再把它当后续工作。
    def test_the_reconcile_time_drives_the_recent_terminal_window(self, tmp_path):
        agent, store, thread, claim = _setup(tmp_path)
        child = _real_child(agent, thread, claim.run_id)
        _finish(agent, thread, claim, runtime_status="unfinished", runtime_reason="TOOL_OPERATION_OUTCOME_UNKNOWN")
        since = float(agent.scheduler_repository.get_active_run(claim.run_id)["waiting_since"])
        _end_child(agent, child.id, ended_at=since + 10)
        assert _reconcile_confirmed(agent, claim.run_id, since + 2 * GRACE) is not None
        assert [row["error_code"] for row in _history(agent)] == [SCHEDULED_TASK_WAITING_WITHOUT_FOLLOW_UP]

    @pytest.mark.parametrize("status", ["CANCELLED", "ABANDONED"])
    def test_children_whose_status_never_notifies_the_parent_do_not_count(self, tmp_path, status):
        agent, _store, thread, claim = _setup(tmp_path)
        child = _real_child(agent, thread, claim.run_id)
        _end_child(agent, child.id, status, ended_at=time.time())
        facts = _facts(agent, thread.thread_id, claim.run_id, recent=GRACE)
        assert FOLLOW_UP_UNSETTLED_SUBAGENT not in facts.present and FOLLOW_UP_OPEN_SUBAGENTS not in facts.present

    def test_a_nested_child_notifies_its_subagent_parent_not_the_task(self, tmp_path):
        agent, _store, thread, claim = _setup(tmp_path)
        parent = _real_child(agent, thread, claim.run_id)
        _end_child(agent, parent.id, ended_at=1.0)
        nested = _real_child(agent, thread, claim.run_id, parent_id=parent.id)
        _end_child(agent, nested.id, ended_at=time.time())
        facts = _facts(agent, thread.thread_id, claim.run_id, recent=GRACE)
        assert FOLLOW_UP_UNSETTLED_SUBAGENT not in facts.present


# be 复审 B 的 M-B1：Goal 续跑先 mark_handled 上一条唤醒、再发下一条，对账可能恰好落在这个空隙里。按"没有后续工作"
# 结算要隔一个判定周期两次确认，健康的长 Goal 不会被误结算。
class TestGoalContinuationGap:
    def _goal_run(self, tmp_path):
        agent, store, thread, claim = _setup(tmp_path)
        store.goals.create({"thread_id": thread.thread_id, "task_id": claim.run_id, "objective": "持续推进"})
        first = self._continue(store, thread, claim, 1_002.5)
        _finish(agent, thread, claim, runtime_status="completed", runtime_reason="")
        waiting = agent.scheduler_repository.get_active_run(claim.run_id)
        assert waiting["status"] == "waiting"
        return agent, store, thread, claim, first, float(waiting["waiting_since"])

    @staticmethod
    def _continue(store, thread, claim, now):
        return store.wakes.raise_signal({"thread_id": thread.thread_id, "root_task_id": claim.run_id,
                                         "reason": "thread_goal_continue", "now": now})

    def _assert_still_running(self, agent, store, thread, claim):
        assert agent.scheduler_repository.get_active_run(claim.run_id)["status"] == "waiting"
        assert store.tasks.load(claim.run_id).status == "active"
        assert store.goals.load(thread.thread_id, task_id=claim.run_id).status == "active"
        assert _history(agent) == [] and pending_host_notices(store, thread.thread_id) == ()

    # be 的探针 P3 改写：对账落在续跑空隙里只记下，下一条续跑唤醒一出现就清掉，任务和 Goal 都不受影响。
    def test_a_reconcile_in_the_continuation_gap_does_not_settle_a_healthy_goal(self, tmp_path):
        agent, store, thread, claim, first, since = self._goal_run(tmp_path)
        assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=since + 7_200) is None
        store.wakes.mark_handled(first.wake_signal_id)
        assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=since + 7_200 + 61) is None
        self._continue(store, thread, claim, since + 7_200 + 62)
        assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=since + 7_200 + 122) is None
        self._assert_still_running(agent, store, thread, claim)

    # 正向对照：跨多个宽限期的健康长 Goal，每一片之间都有一次对账落在空隙里，从头到尾都不会被结算。
    def test_a_healthy_goal_across_many_grace_periods_is_never_settled(self, tmp_path):
        agent, store, thread, claim, wake, since = self._goal_run(tmp_path)
        at = since + GRACE
        for _slice in range(12):
            assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=at) is None
            store.wakes.mark_handled(wake.wake_signal_id)
            assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=at + 61) is None
            wake = self._continue(store, thread, claim, at + 62)
            at += 300
        self._assert_still_running(agent, store, thread, claim)

    def test_a_confirmed_absence_still_settles_after_the_second_look(self, tmp_path):
        agent, store, thread, claim, first, since = self._goal_run(tmp_path)
        store.wakes.mark_handled(first.wake_signal_id)
        assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=since + GRACE) is None
        assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=since + GRACE + 59.9) is None
        assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=since + GRACE + CONFIRM) is not None
        assert [row["error_code"] for row in _history(agent)] == [SCHEDULED_TASK_WAITING_WITHOUT_FOLLOW_UP]
        [notice] = pending_host_notices(store, thread.thread_id)
        assert "不能只靠" in notice.text and "进度策略" in notice.text


# be 复审 S4：没有机制保证会自己消失的事实（Goal、guidance、进度策略）只在宽限期内算后续工作。
class TestGraceBoundFacts:
    @pytest.mark.parametrize("fact", ["goal", "guidance", "policy"])
    def test_a_grace_bound_fact_holds_the_run_only_until_the_grace_period(self, tmp_path, fact):
        agent, store, thread, claim = _setup(tmp_path)
        if fact == "goal":
            store.goals.create({"thread_id": thread.thread_id, "task_id": claim.run_id, "objective": "持续推进"})
        elif fact == "guidance":
            store.guidance.append({"target_type": "task", "target_id": claim.run_id, "message": "继续", "now": 1_002})
        else:
            store.progress.create({"thread_id": thread.thread_id, "task_id": claim.run_id, "interval_seconds": 60,
                                   "route_channel": "internal", "route_target": "t", "now": 1_002})
        _finish(agent, thread, claim, runtime_status="unfinished", runtime_reason="TOOL_OPERATION_OUTCOME_UNKNOWN")
        since = float(agent.scheduler_repository.get_active_run(claim.run_id)["waiting_since"])
        assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=since + GRACE - 1) is None
        assert _reconcile_confirmed(agent, claim.run_id, since + GRACE) is not None
        [row] = _history(agent)
        assert (row["status"], row["error_code"]) == ("failed", SCHEDULED_TASK_WAITING_WITHOUT_FOLLOW_UP)

    def test_the_grace_bound_set_is_exactly_the_contract(self):
        assert {FOLLOW_UP_ACTIVE_GOAL, FOLLOW_UP_PENDING_GUIDANCE, FOLLOW_UP_ENABLED_POLICY} == GRACE_BOUND_FACTS


# be 复审 S1：宽限期不写死，从现有配置 orphan_supervision_interval_seconds 推出。
class TestGraceFromConfig:
    @pytest.mark.parametrize(("interval", "grace"), [(60, 600.0), (200, 1000.0), (0, 600.0), (-5, 600.0), ("x", 600.0)])
    def test_grace_is_max_of_floor_and_five_supervision_intervals(self, interval, grace):
        assert waiting_grace_seconds(interval) == grace

    def test_the_agent_wires_the_configured_grace(self, tmp_path):
        agent = SimpleAgent(AgentConfig(enable_tools=False, memory_path="memory.jsonl",
                                        orphan_supervision_interval_seconds=200), tmp_path)
        assert agent.scheduler_service.follow_up.grace_seconds == 1000.0
        assert agent.scheduler_service.follow_up.facts.keywords == {"recent_seconds": 1000.0}

    def test_a_longer_grace_delays_the_stale_exit(self, tmp_path, monkeypatch):
        agent, store, thread, claim = _setup(tmp_path)
        monkeypatch.setattr(agent.scheduler_service, "follow_up",
                            replace(agent.scheduler_service.follow_up, grace_seconds=1000.0))
        wake = _lifecycle_wake(store, thread, claim)
        _finish(agent, thread, claim, runtime_status="unfinished", runtime_reason="TOOL_OPERATION_OUTCOME_UNKNOWN")
        since = float(agent.scheduler_repository.get_active_run(claim.run_id)["waiting_since"])
        store.wakes.mark_handled(wake.wake_signal_id, now=since)
        assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=since + 999) is None
        assert _reconcile_confirmed(agent, claim.run_id, since + 1000) is not None


def test_host_notice_merges_per_job_so_repeated_failures_do_not_pile_up(tmp_path):
    agent, store, thread, claim = _setup(tmp_path)
    _finish(agent, thread, claim, runtime_status="unfinished", runtime_reason="TOOL_OPERATION_OUTCOME_UNKNOWN")
    run = agent.scheduler_repository.reserve_due_runs(now=NEXT_PERIOD)[0]
    claimed = agent.scheduler_repository.claim_run(str(run["run_id"]), lease_seconds=300, now=time.time())
    second = SchedulerRunClaim(run_id=str(run["run_id"]), claim_id=str(claimed["claim_id"]), run=claimed)
    store.tasks.bind({"thread_id": thread.thread_id, "task_id": second.run_id, "goal": "定时诊断", "now": 1_700})
    _finish(agent, thread, second, runtime_status="unfinished", runtime_reason="TOOL_OPERATION_OUTCOME_UNKNOWN")
    assert len(pending_host_notices(store, thread.thread_id)) == 1
    assert [row["status"] for row in _history(agent)] == ["failed", "failed"]


def test_notices_from_different_jobs_stay_separate(tmp_path):
    agent, store, thread, claim = _setup(tmp_path)
    _create_job(agent, thread.thread_id, "other")
    run = agent.scheduler_repository.reserve_due_runs(now=1_000)[0]
    claimed = agent.scheduler_repository.claim_run(str(run["run_id"]), lease_seconds=300, now=1_001)
    other = SchedulerRunClaim(run_id=str(run["run_id"]), claim_id=str(claimed["claim_id"]), run=claimed)
    store.tasks.bind({"thread_id": thread.thread_id, "task_id": other.run_id, "goal": "另一个定时", "now": 1_002})
    for current in (claim, other):
        _finish(agent, thread, current, runtime_status="unfinished", runtime_reason="TOOL_OPERATION_OUTCOME_UNKNOWN")
    assert {notice.source for notice in pending_host_notices(store, thread.thread_id)} == {
        f"scheduler:{claim.run['job_id']}", f"scheduler:{other.run['job_id']}"}


# 函数用途: 用真实后台运行时跑一轮定时执行；模型尝试替换成"工具结果无法确认、回合没做完"的结构化结果。
def _tick_with_unknown_tool_outcome(tmp_path, monkeypatch):
    from agent_py_agent.agent.agent_core.models import AgentRunResult
    from agent_py_agent.agent.backends.base import EchoBackend
    from agent_py_agent.agent.conversation import (
        BackgroundMainAgentRuntime,
        BackgroundMainAgentScheduler,
        FakeDeliveryService,
    )

    agent = SimpleAgent(AgentConfig(enable_tools=False, memory_path="memory.jsonl"), tmp_path)
    store = agent.conversation_store
    thread = store.threads.get_or_create({
        "canonical_user_id": "user-1", "channel": "internal", "channel_conversation_id": "thread-e2e",
        "channel_user_id": "user-1", "now": 900.0,
    })
    # 先通过真实的调度选模；只注入离线后端，不能让空模型目录在工具回执前暂停本轮。
    agent.backend = EchoBackend()
    _create_job(agent, thread.thread_id, "diag")
    monkeypatch.setattr(agent, "run", lambda prompt, **_kwargs: AgentRunResult(
        prompt=prompt, response="有一个命令的结果无法确认，已停下。", backend="fake", used_memories=0,
        runtime_status="unfinished", runtime_reason="TOOL_OPERATION_OUTCOME_UNKNOWN"))
    runtime = BackgroundMainAgentRuntime(agent=agent, store=store, channels=FakeDeliveryService())
    scheduler = BackgroundMainAgentScheduler({"runtime": runtime, "store": store,
                                              "scheduler_service": agent.scheduler_service})
    return agent, store, thread, scheduler, scheduler.tick(now=1_000)


def test_end_to_end_unknown_tool_outcome_does_not_stop_the_schedule(tmp_path, monkeypatch):
    agent, store, thread, scheduler, reports = _tick_with_unknown_tool_outcome(tmp_path, monkeypatch)
    [report] = reports
    assert (report.runtime_status, report.runtime_reason) == ("unfinished", "TOOL_OPERATION_OUTCOME_UNKNOWN")
    [row] = _history(agent)
    assert (row["status"], row["error_code"]) == ("failed", SCHEDULED_TASK_TOOL_OUTCOME_UNKNOWN)
    assert store.tasks.load(str(row["run_id"])).status == "blocked"
    assert pending_host_notices(store, thread.thread_id)[0].code == SCHEDULED_TASK_TOOL_OUTCOME_UNKNOWN
    assert len(scheduler.tick(now=NEXT_PERIOD)) == 1
    assert [item["status"] for item in _history(agent)] == ["failed", "failed"]


# 函数用途: 以一条合法记录为底写一份实例字段损坏的坏记录（生产形状），completion_target 按参数改写或删掉；
#   "unparseable" 写成截断的 JSON。确认它真的产生读取错误。
def _write_broken_process_record(authority, valid, target):
    path = authority.root / "bg-broken.json"
    if target == "unparseable":
        path.write_text("{truncated", encoding="utf-8")
    else:
        broken = dict(valid, session_id="bg-broken", launcher_pid="not-an-int")
        if target == "missing":
            broken.pop("completion_target", None)
        else:
            broken["completion_target"] = target if not target else {**valid["completion_target"], **target}
        path.write_text(json.dumps(broken), encoding="utf-8")
    assert authority.list_records()[1], "fixture must actually produce a read error"


class TestPendingProcessCompletion:
    def test_real_process_record_counts_until_its_notice_is_sent(self, tmp_path):
        from agent_py_agent.agent.conversation.process_events import (
            reconcile_process_completions,
            task_has_pending_process_completion,
        )
        from agent_py_agent.tests.test_process_completion_events import _fixture

        agent, params, _authority = _fixture(tmp_path)
        assert task_has_pending_process_completion(agent, params.task_id) is True
        assert task_has_pending_process_completion(agent, "task-other") is False
        assert reconcile_process_completions(agent) == 1
        assert task_has_pending_process_completion(agent, params.task_id) is False

    def test_a_record_for_another_conversation_store_does_not_count(self, tmp_path):
        from agent_py_agent.agent.conversation.process_events import (
            task_has_pending_process_completion,
        )
        from agent_py_agent.agent.conversation.store import ConversationStore
        from agent_py_agent.tests.test_process_completion_events import _fixture

        agent, params, _authority = _fixture(tmp_path)
        other = SimpleNamespace(conversation_store=ConversationStore(tmp_path / "owner" / "other-conversations"),
                                home_paths=agent.home_paths, config=agent.config)
        assert task_has_pending_process_completion(other, params.task_id) is False

    # 坏的后台命令记录：能解析出不属于本任务（没有完成通知目标——缺键或盘上的规范空形状 {}——，或目标指向别的任务 /
    # 别的会话存储）就不计入。底记录先把完成通知发掉，这样判定只能靠坏记录的归属。
    @pytest.mark.parametrize(("target", "raises"), [
        ("unparseable", True),
        ({"task_id": "task-a"}, True),
        ({"task_id": "another-task"}, False),
        ({"task_id": "task-a", "store_root": "/elsewhere"}, False),
        ("missing", False),
        ({}, False),
    ], ids=["unparseable", "this-task", "another-task", "another-store", "missing-target", "empty-target"])
    def test_corrupt_records_count_only_when_they_may_belong_to_the_task(self, tmp_path, target, raises):
        from agent_py_agent.agent.conversation.process_events import (
            reconcile_process_completions,
            task_has_pending_process_completion,
        )
        from agent_py_agent.agent.tooling.process_registry import ProcessSessionAuthorityError
        from agent_py_agent.tests.test_process_completion_events import _fixture

        agent, params, authority = _fixture(tmp_path)
        [valid] = authority.list_records()[0]
        assert reconcile_process_completions(agent) == 1
        _write_broken_process_record(authority, valid, target)
        if raises:
            with pytest.raises(ProcessSessionAuthorityError):
                task_has_pending_process_completion(agent, params.task_id)
        else:
            assert task_has_pending_process_completion(agent, params.task_id) is False

    # be 复审 P1/P2：同类坏记录不能遮住本任务确认存在的待通知记录，无论坏记录归属是否可知。
    @pytest.mark.parametrize("target", ["unparseable", {"task_id": "task-a"}, {}], ids=["unparseable", "this-task", "empty"])
    def test_a_confirmed_pending_record_wins_over_a_corrupt_one(self, tmp_path, target):
        from agent_py_agent.agent.conversation.process_events import (
            task_has_pending_process_completion,
        )
        from agent_py_agent.tests.test_process_completion_events import _fixture

        agent, params, authority = _fixture(tmp_path)
        [valid] = authority.list_records()[0]
        _write_broken_process_record(authority, valid, target)
        assert task_has_pending_process_completion(agent, params.task_id) is True

    def test_unreadable_process_authority_raises_instead_of_reporting_none(self, tmp_path, monkeypatch):
        from agent_py_agent.agent.conversation.process_events import (
            task_has_pending_process_completion,
        )
        from agent_py_agent.agent.tooling.process_registry import ProcessSessionAuthorityError
        from agent_py_agent.agent.tooling.process_session_store import ProcessSessionStore
        from agent_py_agent.tests.test_process_completion_events import _fixture

        agent, params, _authority = _fixture(tmp_path)
        # 全量和候选查询已共用这个权威读底座；在实际读口注入故障，不弱化必须上抛的断言。
        monkeypatch.setattr(ProcessSessionStore, "_load_records_projection_cached",
                            lambda self, **kwargs: ([], [{"code": "BROKEN"}]))
        with pytest.raises(ProcessSessionAuthorityError):
            task_has_pending_process_completion(agent, params.task_id)
