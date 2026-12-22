"""答应过的转告：监控账一时写不进去也不能丢；通知机器人长时间发不出去也不刷屏。"""
from __future__ import annotations

from contextlib import suppress
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.assets import AssetLockBusy
from agent_py_agent.agent.conversation import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
    runtime,
)
from agent_py_agent.agent.conversation.channels import UrgentOutcome
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.delivery.registry import NOTIFY_CHANNEL
from agent_py_agent.agent.scheduler import notice_reach
from agent_py_agent.agent.scheduler.repository import SchedulerStateError
from agent_py_agent.agent.scheduler.watchdog import RUN_BUDGET_CODE
from agent_py_agent.agent.user_space.owner_quota import OwnerQuotaExceeded
from agent_py_agent.tests._monitor_reach import (
    MAIL,
    OWNERS,
    PHONE,
    TARGET,
    attention,
    create,
    heard,
    latest,
    pending,
    reach_case,
    run_round,
    schedule,
)

NOTIFY = {"people": [PHONE, MAIL], "urgent": ["sms"]}
FULL = {"urgent": ["phone"], "notify": NOTIFY}
FINDING = "库存只剩 3 件"
ERRORS = {
    "busy": SchedulerStateError("synthetic", error_code="SCHEDULER_STORE_BUSY"),
    "quota": OwnerQuotaExceeded(SimpleNamespace(used_bytes=9, projected_bytes=10, max_bytes=9)),
    "disk": OSError(28, "synthetic"),
}


def _break_ledger(monkeypatch, case, error):
    """监控账从现在起写不进去；返回的开关关掉后恢复。"""
    real, state = case.repo.update_job_attention, SimpleNamespace(down=True, refused=0)

    def write(*args, **kwargs):
        if state.down:
            state.refused += 1
            raise error
        return real(*args, **kwargs)

    monkeypatch.setattr(case.repo, "update_job_attention", write)
    return state


def _refuse(*_args, **_kwargs):
    raise AssetLockBusy("synthetic store lock busy")


def _tick(case, now):
    case.agent.scheduler_service.enqueue_ready_runs(now=now)
    case.scheduler.tick(now=now)
    case.senders.settle()


def _restart(case, monkeypatch):
    """换一个进程：同一份磁盘，内存里什么都没有。"""
    calls = case.agent.backend.generate
    agent = SimpleAgent(case.agent.config, case.root)
    agent.scheduler_service.monitor_jitter_window_seconds = 0
    agent.backend, agent.delivery_service = case.agent.backend, case.transport
    agent.backend.generate = calls
    runtime = BackgroundMainAgentRuntime(agent=agent, store=agent.conversation_store, channels=case.transport)
    case.agent, case.repo = agent, agent.scheduler_repository
    case.scheduler = BackgroundMainAgentScheduler({"runtime": runtime, "store": agent.conversation_store,
                                                   "scheduler_service": agent.scheduler_service})


def _told_once(case, finding=FINDING):
    assert sorted(case.transport.messages, key=str).count(("feishu", TARGET[case.owner], finding)) <= 1
    assert sorted(target for channel, target, text in case.transport.messages if channel == NOTIFY_CHANNEL and text == finding) == [
        "on_li", "on_zhang"]
    assert sorted(ring[1:3] for ring in case.transport.rings if ring[0] == NOTIFY_CHANNEL) == [("on_li", "sms"), ("on_zhang", "sms")]


@pytest.mark.parametrize("owner", OWNERS)
@pytest.mark.parametrize("error", list(ERRORS))
@pytest.mark.parametrize("restart", [False, True])
def test_a_ledger_that_fails_around_the_send_delays_the_others_but_loses_nobody(tmp_path, monkeypatch, owner, error, restart):
    case = reach_case(tmp_path, monkeypatch, owner)
    job = create(case, FULL)
    ledger = _break_ledger(monkeypatch, case, ERRORS[error])
    row = run_round(case, job)
    due = float(job["next_run_at"])
    # 创建人的通知不等账，照发照响；别人暂时还没收到，唤醒留着。
    assert ledger.refused and row["status"] == "done" and case.transport.texts() == [FINDING]
    assert [ring[:3] for ring in case.transport.rings] == [("feishu", TARGET[owner], "phone")]
    thought = []
    case.agent.backend.generate = lambda *_args, **_kwargs: thought.append(1)
    _tick(case, due + 31)
    assert case.transport.texts(NOTIFY_CHANNEL) == [] and case.transport.texts() == [FINDING]
    ledger.down = False
    if restart:
        _restart(case, monkeypatch)
    _tick(case, due + 62)
    _tick(case, due + 93)
    _told_once(case)
    assert thought == []  # 只补写和转告，没有再跑一遍模型
    assert case.transport.texts() == [FINDING] and [ring[0] for ring in case.transport.rings].count("feishu") == 1
    row = latest(case, job)
    assert row["status"] == "done" and row["delivery_status"] == "sent"
    assert row["notice_outcomes"]["rings"]["result"][0]["text"] == "电话加急已打出"
    assert [person["status"] for person in row["notice_outcomes"]["people"][""]] == ["sent", "sent"]
    assert case.agent.conversation_store.wakes.pending() == [] and pending(case, job) == []


@pytest.mark.parametrize("owner", OWNERS)
def test_the_next_round_is_on_time_while_the_others_are_still_owed(tmp_path, monkeypatch, owner):
    case = reach_case(tmp_path, monkeypatch, owner)
    job = create(case, FULL)
    ledger = _break_ledger(monkeypatch, case, ERRORS["busy"])
    first = run_round(case, job)
    second = run_round(case, job, text="库存只剩 2 件")
    assert (first["scheduled_for"], second["scheduled_for"]) == (job["next_run_at"], job["next_run_at"] + 600)
    assert second["status"] == "done" and case.transport.texts() == [FINDING, "库存只剩 2 件"]
    ledger.down = False
    _tick(case, float(job["next_run_at"]) + 640)
    _tick(case, float(job["next_run_at"]) + 680)
    assert sorted(case.transport.texts(NOTIFY_CHANNEL)) == ["库存只剩 2 件"] * 2 + [FINDING] * 2
    assert len(case.transport.rings) == 6 and case.transport.texts() == [FINDING, "库存只剩 2 件"]


@pytest.mark.parametrize("owner", OWNERS)
def test_a_round_ended_by_its_time_limit_still_pays_what_it_owes(tmp_path, monkeypatch, owner):
    """回复按时写好、转告没写进账，收口却落在时限之后，这一轮记成超时：只留档的回复没有外发回执，答应的转告照样要送到。"""
    case = reach_case(tmp_path, monkeypatch, owner)
    outcome, payload = schedule(case, "create", delivery={"mode": "local", "notify": NOTIFY}, policy={"run_timeout_seconds": 300})
    assert outcome.ok, payload
    job = case.repo.get_job(payload["job"]["job_id"])
    ledger, finish, due = _break_ledger(monkeypatch, case, ERRORS["busy"]), case.agent.scheduler_service.finish, float(job["next_run_at"])

    def close_late(claim, **options):
        return finish(claim, **{**options, "now": case.repo.get_active_run(claim.run_id)["run_deadline_at"] + 1})

    monkeypatch.setattr(case.agent.scheduler_service, "finish", close_late)
    row = run_round(case, job)
    assert row["cancel_reason"] == RUN_BUDGET_CODE and case.transport.texts(NOTIFY_CHANNEL) == []
    ledger.down = False
    _tick(case, due + 31)
    _tick(case, due + 62)
    _told_once(case)
    assert [person["status"] for person in latest(case, job)["notice_outcomes"]["people"][""]] == ["sent", "sent"]
    assert case.transport.texts().count(FINDING) == 0 and case.agent.conversation_store.wakes.pending() == []


def test_a_result_that_lost_its_chat_still_reaches_the_other_people(tmp_path, monkeypatch):
    """创建人那份没发出去，原会话随后没了，这份结果按送不到结案：答应转告的人照样要收到。"""
    case = reach_case(tmp_path, monkeypatch, "feishu-user")
    job, store = create(case, FULL), case.agent.conversation_store
    ledger, due = _break_ledger(monkeypatch, case, ERRORS["busy"]), float(job["next_run_at"])
    case.transport.refusals[TARGET["feishu-user"]] = {"delivery_status": "failed", "error_code": "synthetic"}
    run_round(case, job)
    store.storage.thread_path(case.source.thread_id).unlink()
    with suppress(BlockingIOError):
        _tick(case, due + 31)
    assert case.transport.messages == [] and len(store.wakes.pending()) == 1
    ledger.down = False
    _tick(case, due + 62)
    _tick(case, due + 93)
    _told_once(case)
    row = latest(case, job)
    assert row["delivery_status"] == "failed" and "绑定" in row["delivery_reason"]
    assert store.wakes.pending() == [] and case.transport.texts() == []


@pytest.mark.parametrize("owner", OWNERS)
def test_a_ledger_that_cannot_be_read_for_a_moment_does_not_end_the_wake(tmp_path, monkeypatch, owner):
    """重投前要看一眼监控还在不在：这一眼正好读不出来，不能当成"没有要送的"把唤醒结掉。"""
    case = reach_case(tmp_path, monkeypatch, owner)
    job = create(case, FULL)
    ledger, due = _break_ledger(monkeypatch, case, ERRORS["busy"]), float(job["next_run_at"])
    run_round(case, job)
    ledger.down = False
    look, looks = runtime._scheduled_delivery_pending, []

    def look_while_busy(scheduler, signal):
        looks.append(signal.wake_signal_id)
        with monkeypatch.context() as busy:
            busy.setattr(case.repo, "get_job", _refuse)
            return look(scheduler, signal)

    with monkeypatch.context() as patch:
        patch.setattr(runtime, "_scheduled_delivery_pending", look_while_busy)
        with suppress(BlockingIOError):
            _tick(case, due + 31)
    assert len(looks) == 1 and case.transport.texts(NOTIFY_CHANNEL) == []
    _tick(case, due + 62)
    _tick(case, due + 93)
    _told_once(case)


@pytest.mark.parametrize("owner", ["feishu-user", "feishu-group", "tui-admin"])
@pytest.mark.parametrize("mode", ["local", "origin"])
@pytest.mark.parametrize("restart", [False, True])
def test_monitors_without_a_message_of_their_own_keep_the_promise_too(tmp_path, monkeypatch, owner, mode, restart):
    """只留档的监控、写在本机会话里的监控：补转告时不能把留档的正文发出去。"""
    case = reach_case(tmp_path, monkeypatch, owner)
    outcome, payload = schedule(case, "create", delivery={"mode": mode, "notify": NOTIFY})
    assert outcome.ok, payload
    job = case.repo.get_job(payload["job"]["job_id"])
    ledger = _break_ledger(monkeypatch, case, ERRORS["busy"])
    run_round(case, job)
    before = list(case.transport.messages)
    ledger.down = False
    if restart:
        _restart(case, monkeypatch)
    _tick(case, float(job["next_run_at"]) + 31)
    _tick(case, float(job["next_run_at"]) + 62)
    _told_once(case)
    assert [row for row in case.transport.messages if row[0] == "feishu"] == before
    assert len(before) == (1 if mode == "origin" and owner != "tui-admin" else 0)
    rows = case.agent.conversation_store.messages.recent(job["thread_id"], limit=50)
    assert len([row for row in rows if row.role == "assistant" and row.content == FINDING]) <= 1


def test_a_failed_ring_is_still_told_when_the_ledger_was_down(tmp_path, monkeypatch):
    case = reach_case(tmp_path, monkeypatch, "feishu-user")
    case.transport.ring_answers[("feishu", "phone")] = UrgentOutcome("phone", "rejected", 230024)
    job = create(case, {"urgent": ["phone"]})
    ledger = _break_ledger(monkeypatch, case, ERRORS["busy"])
    run_round(case, job)
    ledger.down = False
    for step in (31, 62, 93):
        _tick(case, float(job["next_run_at"]) + step)
    assert len([text for text in heard(case) if "电话加急没打出去" in text]) == 1 and len(case.transport.rings) == 1
    assert latest(case, job)["notice_outcomes"]["rings"]["result"][0]["status"] == "rejected"


def test_a_deleted_monitor_owes_nobody(tmp_path, monkeypatch):
    case = reach_case(tmp_path, monkeypatch, "feishu-user")
    job = create(case, FULL)
    ledger = _break_ledger(monkeypatch, case, ERRORS["busy"])
    run_round(case, job)
    ledger.down = False
    case.repo.delete_job(job["job_id"], expected_version=None)
    _tick(case, float(job["next_run_at"]) + 31)
    assert case.transport.texts(NOTIFY_CHANNEL) == [] and case.agent.conversation_store.wakes.pending() == []


# ---- 通知机器人长时间发不出去 ----

def _round_with_dead_bot(case, job, number, now):
    run = {"run_id": f"srun_{number}", "job_id": job["job_id"], "delivery_extras": job["delivery_extras"]}
    assert notice_reach.queue_people(case.agent, run, f"第 {number} 轮", now=now)
    notice_reach.send_people_notices(case.agent, job["job_id"], case.transport, now=now)


def test_sixty_rounds_with_a_dead_bot_are_three_messages_that_name_the_count(tmp_path, monkeypatch):
    case = reach_case(tmp_path, monkeypatch, "feishu-user")
    job = create(case, {"notify": {"people": [PHONE]}})
    case.transport.refusals["on_zhang"] = {"delivery_status": "failed", "error_code": "CHANNEL_SEND_FAILED"}
    for number in range(1, 61):
        _round_with_dead_bot(case, job, number, 1000 + 60 * number)
    said = heard(case)
    assert len(said) == 2 and "不逐轮提醒，恢复后告诉你一共几轮" in said[0] and "已有 16 轮的结果，通知机器人没有通知到 张三：" in said[1], said
    assert len(pending(case, job)) == 16 and attention(case, job)["people_missed"]["rounds"] == 44
    # 恢复后还在排队的照常送到，并补上总数。
    case.transport.refusals.clear()
    notice_reach.send_people_notices(case.agent, job["job_id"], case.transport, now=1000 + 60 * 60 + 7200)
    assert len(case.transport.texts(NOTIFY_CHANNEL)) == 16 and pending(case, job) == []
    assert len(heard(case)) == 3 and "共有 44 轮的结果没有通知到 张三，现在通知机器人恢复了" in heard(case)[-1]
    assert "people_missed" not in attention(case, job)


def test_the_notice_that_is_being_sent_is_never_the_one_given_up(tmp_path, monkeypatch):
    """25 轮挤在一条卡住的发送后面：放弃的是排在它后面的 9 轮，它自己送到了就记送到，创建人只听到一次开头和一次总数。"""
    import threading

    case = reach_case(tmp_path, monkeypatch, "feishu-user")
    job = create(case, {"notify": {"people": [PHONE]}})
    gate, entered, deliver = threading.Event(), threading.Event(), case.transport.deliver

    def stuck(context, envelope):
        if context.channel == NOTIFY_CHANNEL and not entered.is_set():
            entered.set()
            assert gate.wait(60)
        return deliver(context, envelope)

    case.transport.deliver = stuck
    runs = []
    for number in range(25):
        runs.append(run_round(case, job, text=f"第 {number} 轮", settle=False)["run_id"])
        assert entered.wait(60)
    assert len(pending(case, job)) == 16
    gate.set()
    case.senders.settle()
    arrived = case.transport.texts(NOTIFY_CHANNEL)
    outcomes = attention(case, job)["notice_outcomes"]
    status = [outcomes[run]["people"][""][0]["status"] for run in runs]
    assert status == ["sent" if f"第 {number} 轮" in arrived else "failed" for number in range(25)]
    assert status[0] == "sent" and status.count("failed") == 9 and len(case.transport.texts()) - len(heard(case)) == 25
    assert len(heard(case)) == 2 and "共有 9 轮的结果没有通知到 张三" in heard(case)[-1], heard(case)


def test_a_notice_given_up_a_moment_before_it_arrived_is_recorded_as_delivered(tmp_path, monkeypatch):
    case = reach_case(tmp_path, monkeypatch, "feishu-user")
    job = create(case, {"notify": NOTIFY})

    def queue(number):
        run = {"run_id": f"srun_{number}", "job_id": job["job_id"], "delivery_extras": job["delivery_extras"]}
        notice_reach.queue_people(case.agent, run, f"第 {number} 轮", now=1000 + number)

    queue(0)
    (first,) = pending(case, job)
    for number in range(1, 17):  # 第 17 条挤掉了发送方已经读出、还没来得及标记的第 1 条
        queue(number)
    assert attention(case, job)["people_missed"]["rounds"] == 1
    sent = {union_id: {"status": "sent", "reason": ""} for union_id in ("on_zhang", "on_li")}
    case.repo.update_job_attention(job["job_id"], lambda current: notice_reach._settle_people(current, first, sent, 2000), now=2000)
    after = attention(case, job)
    assert after["notice_outcomes"]["srun_0"]["people"][""] == [{"label": "张三", "status": "sent"}, {"label": "李四", "status": "sent"}]
    assert after["people_missed"]["rounds"] == 0 and len(pending(case, job)) == 16


def test_another_reason_is_said_at_once(tmp_path, monkeypatch):
    case = reach_case(tmp_path, monkeypatch, "feishu-user")
    job = create(case, {"notify": {"people": [PHONE]}})
    case.access.reason = "使用权已收回"
    for number in range(1, 6):
        _round_with_dead_bot(case, job, number, 1000 + 60 * number)
    assert len(heard(case)) == 1 and "使用权已收回" in heard(case)[0]
    case.access.reason = "还没有配置通知机器人"
    _round_with_dead_bot(case, job, 6, 2000)
    assert "还没有配置通知机器人" in heard(case)[-1] and len(heard(case)) == 2


def test_a_late_outcome_leaves_a_true_line_in_an_old_round(tmp_path, monkeypatch):
    """收口时还没发到、之后的结果又被更新的轮次挤出账面：历史只说收口那一刻的事，不说一直没有。"""
    entry = {"rings": {}, "people": {"": [{"label": "张三", "status": "pending", "reason": "通知机器人暂时发不出去（CHANNEL_SEND_FAILED）"}]}, "told": []}
    assert notice_reach.outcome_text(entry) == "通知机器人：张三 这一轮结束时还没有发到（通知机器人暂时发不出去（CHANNEL_SEND_FAILED））"
