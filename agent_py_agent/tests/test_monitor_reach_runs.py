"""监控运行时的加急和转告：哪条通知响、结果记在哪、失败怎么说、在哪里中断都不重复也不漏。"""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.background_delivery import flush_attention
from agent_py_agent.agent.conversation.channels import UrgentOutcome
from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
from agent_py_agent.agent.delivery.registry import NOTIFY_CHANNEL
from agent_py_agent.agent.gateway_parts.control_service import GatewayControlScope
from agent_py_agent.agent.gateway_parts.schedule_control import execute_schedule_control
from agent_py_agent.agent.scheduler import notice_reach
from agent_py_agent.agent.scheduler.dispatch import _AttentionWake
from agent_py_agent.agent.scheduler.monitor_attention import apply_attention
from agent_py_agent.agent.scheduler.repository import SchedulerStateError
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.tests._monitor_reach import (
    CREATOR,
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
OK_PEOPLE = [{"label": label, "status": "sent", "rings": [{"kind": "sms", "status": "confirmed", "text": "短信加急已发出"}]}
             for label in ("张三", "李四")]


def _ringing_people(owner):
    # 群里只提醒监控创建人；单聊不写收件人，就是对方本人。
    return (CREATOR[owner],) if owner == "feishu-group" else ()


@pytest.mark.parametrize("owner", OWNERS)
def test_a_finding_rings_its_target_and_reaches_every_listed_person_once(tmp_path, monkeypatch, owner):
    case = reach_case(tmp_path, monkeypatch, owner)
    job = create(case, FULL)
    row = run_round(case, job)
    assert row["status"] == "done" and row["delivery_status"] == "sent", row
    main = ("feishu", TARGET[owner], "phone", _ringing_people(owner))
    assert case.transport.rings.count(main) == 1
    assert sorted(ring for ring in case.transport.rings if ring != main) == [
        (NOTIFY_CHANNEL, "on_li", "sms", ()), (NOTIFY_CHANNEL, "on_zhang", "sms", ())]
    assert sorted(case.transport.messages) == sorted([("feishu", TARGET[owner], "库存只剩 3 件"),
        (NOTIFY_CHANNEL, "on_li", "库存只剩 3 件"), (NOTIFY_CHANNEL, "on_zhang", "库存只剩 3 件")])
    keys = [context.idempotency_key for context, _envelope in case.transport.calls if context.channel == NOTIFY_CHANNEL]
    assert len(set(keys)) == 2 and all(row["run_id"] in key for key in keys)
    assert not [secret for secret in ("on_zhang", "on_li") if any(secret in key for key in keys)]
    # 每个人、每种加急的结果都在这一轮的记录里。
    outcome = row["notice_outcomes"]
    assert outcome["rings"] == {"result": [{"kind": "phone", "status": "confirmed", "text": "电话加急已打出"}]}
    assert outcome["people"] == {"": OK_PEOPLE} and not attention(case, job)["notices"]
    _outcome, shown = schedule(case, "history", job_id=job["job_id"])
    assert shown["runs"][0]["notice_outcome"] == ("电话加急已打出；通知机器人：张三 已通知（短信加急已发出）；"
                                                  "通知机器人：李四 已通知（短信加急已发出）")
    # 群监控按创建人核对使用权；管理员在 TUI 和飞书里是同一个人，不需要发起人。
    assert case.access.askers[-1] == (None if owner == "tui-admin" else CREATOR[owner])


@pytest.mark.parametrize("owner", OWNERS)
def test_a_reminder_that_runs_once_rings_and_reaches_the_others(tmp_path, monkeypatch, owner):
    """“一小时后打电话提醒我和张三”：只跑一次的监控跑完就结束了，转告不能跟着没了。"""
    case = reach_case(tmp_path, monkeypatch, owner)
    outcome, payload = schedule(case, "create", delivery={**case.delivery, **FULL}, schedule_kind="at", after_seconds=3600, every_seconds=None)
    assert outcome.ok, payload
    job = case.repo.get_job(payload["job"]["job_id"])
    row = run_round(case, job, text="该开会了")
    assert row["status"] == "done" and case.repo.get_job(job["job_id"])["next_run_at"] == 0
    assert case.transport.texts() == ["该开会了"] and case.transport.texts(NOTIFY_CHANNEL) == ["该开会了", "该开会了"]
    assert row["notice_outcomes"]["people"] == {"": OK_PEOPLE}


@pytest.mark.parametrize("owner", ["feishu-user", "feishu-group"])
def test_slash_history_shows_the_outcome(tmp_path, monkeypatch, owner):
    case = reach_case(tmp_path, monkeypatch, owner)
    job = create(case, {"urgent": ["phone"]})
    run_round(case, job)
    space = OwnerIdentity.provider_group("feishu", "oc_team") if owner == "feishu-group" else OwnerIdentity.provider_user("feishu", "ou_creator")
    scope = GatewayControlScope("ou_creator", "feishu", "oc_team" if owner == "feishu-group" else "oc_direct", resolved_owner=space)
    said = execute_schedule_control(case.agent, parse_conversation_control(f"/schedule history {job['alias']}"), scope)
    assert said.ok and "\n  电话加急已打出" in said.message, said


@pytest.mark.parametrize("owner", OWNERS)
def test_the_model_is_told_who_sends_the_result(tmp_path, monkeypatch, owner):
    case = reach_case(tmp_path, monkeypatch, owner)
    job = create(case, FULL)
    case.agent.scheduler_service.enqueue_ready_runs(now=job["next_run_at"])
    (signal,) = case.agent.conversation_store.wakes.pending()
    prompt = signal.metadata["scheduler_prompt"]
    assert prompt.startswith(job["prompt"]) and "由系统发出并电话加急，并由通知机器人同时发给 张三、李四（短信加急）" in prompt
    assert "不要再用 send_message 或 notify_people 重发" in prompt and "on_zhang" not in prompt


@pytest.mark.parametrize("owner", OWNERS)
def test_a_silent_round_reaches_nobody(tmp_path, monkeypatch, owner):
    case = reach_case(tmp_path, monkeypatch, owner)
    job = create(case, FULL)
    row = run_round(case, job, text="")
    assert row is None or row["delivery_status"] != "sent"
    assert case.transport.rings == [] and case.transport.texts(NOTIFY_CHANNEL) == []


def _record(case, run, text, *, status, reason="scheduled_job_due", **options):
    """按生产入口交一条后台回复；status 是任务此刻的真实状态。"""
    from agent_py_agent.agent.conversation.background_delivery import (
        BackgroundDeliveryDependencies,
        record_background_response,
    )
    from agent_py_agent.agent.conversation.channels import DeliveryContext
    from agent_py_agent.agent.conversation.runtime import BackgroundRunRequest
    from agent_py_agent.agent.scheduler.execution import resolve_delivery

    store = case.agent.conversation_store
    signal = next(row for row in store.wakes.pending() if row.root_task_id == run["run_id"])
    request = BackgroundRunRequest(thread_id=signal.thread_id, task_id=signal.root_task_id, reason=signal.reason,
        wake_signal={"wake_signal_id": signal.wake_signal_id, "metadata": dict(signal.metadata), **options.pop("wake", {})})
    origin, channel, target = resolve_delivery(case.agent, store.threads.require(signal.thread_id), request, "feishu", TARGET[case.owner])
    context = DeliveryContext(thread_id=origin.thread_id, task_id=signal.root_task_id, channel=channel, target=target,
                              idempotency_key=f"wake-{signal.wake_signal_id}")
    result = record_background_response(BackgroundDeliveryDependencies(case.agent, store, case.transport, lambda _request: status),
                                        request, context, text, deliver=True, delivery_reason=reason, **options)
    case.senders.settle()
    return result


def _started(case, job):
    now = case.repo.get_job(job["job_id"])["next_run_at"]
    case.agent.scheduler_service.enqueue_ready_runs(now=now)
    signal = case.agent.conversation_store.wakes.pending()[0]
    return case.repo.get_active_run(signal.root_task_id)


@pytest.mark.parametrize("owner", ["feishu-user", "feishu-group"])
@pytest.mark.parametrize("status", ["active", "blocked", ""])
def test_progress_and_questions_to_the_user_never_ring(tmp_path, monkeypatch, owner, status):
    """任务还没完成时发出的回复：开始、进度、请用户处理。"""
    case = reach_case(tmp_path, monkeypatch, owner)
    run = _started(case, create(case, FULL))
    assert _record(case, run, "正在检查，请先确认仓库编号", status=status).delivery_status == "sent"
    assert case.transport.texts() == ["正在检查，请先确认仓库编号"]
    assert case.transport.rings == [] and case.transport.texts(NOTIFY_CHANNEL) == []


@pytest.mark.parametrize("owner", OWNERS)
def test_progress_that_is_delivered_late_does_not_become_a_ringing_result(tmp_path, monkeypatch, owner):
    """过程回复当时没送达、任务完成后才重投：仍是过程回复，同一投递键的内容也不能变。"""
    from agent_py_agent.agent.conversation.background_delivery import (
        cached_owner_delivery,
        frozen_owner_delivery,
    )

    case = reach_case(tmp_path, monkeypatch, owner)
    run = _started(case, create(case, FULL))
    case.transport.refusals[TARGET[owner]] = {"delivery_status": "failed", "error_code": "CHANNEL_SEND_FAILED"}
    assert _record(case, run, "正在检查", status="active").delivery_status == "failed"
    case.transport.refusals.clear()
    (signal,) = [row for row in case.agent.conversation_store.wakes.pending() if row.root_task_id == run["run_id"]]
    frozen = frozen_owner_delivery(cached_owner_delivery(signal))
    assert _record(case, run, frozen.content, status="completed", frozen_retry=frozen).delivery_status == "sent"
    assert case.transport.texts() == ["正在检查"]
    assert case.transport.rings == [] and case.transport.texts(NOTIFY_CHANNEL) == []


@pytest.mark.parametrize("trigger", ["failure_investigation", "workflow_adoption"])
def test_host_rounds_never_ring(tmp_path, monkeypatch, trigger):
    case = reach_case(tmp_path, monkeypatch, "feishu-user")
    run = _started(case, create(case, FULL))
    with case.repo._mutation_scope() as (store, admission):
        store["runs"][run["run_id"]] = {**store["runs"][run["run_id"]], "trigger": trigger}
        case.repo._write_store_unlocked(store, admission)
    _record(case, run, "失败原因查到了", status="completed")
    assert case.transport.rings == [] and case.transport.texts(NOTIFY_CHANNEL) == []


@pytest.mark.parametrize(("severity", "rung"), [("critical", 1), ("info", 0)])
def test_severity_routing_rings_only_the_chosen_target(tmp_path, monkeypatch, severity, rung):
    case = reach_case(tmp_path, monkeypatch, "tui-admin")
    target = {**case.delivery["targets"][0], "min_severity": "error"}
    case.delivery = {"mode": "severity_routed", "targets": [target]}
    run = _started(case, create(case, FULL))
    _record(case, run, "磁盘快满了", status="completed", wake={"severity": severity})
    assert len([ring for ring in case.transport.rings if ring[0] == "feishu"]) == rung
    assert len(case.transport.texts(NOTIFY_CHANNEL)) == 2 * rung


@pytest.mark.parametrize("owner", OWNERS)
def test_a_failed_phone_ring_is_recorded_and_told_once_per_run_without_ringing(tmp_path, monkeypatch, owner):
    case = reach_case(tmp_path, monkeypatch, owner)
    case.transport.ring_answers[("feishu", "phone")] = UrgentOutcome("phone", "rejected", 230024)
    job = create(case, {"urgent": ["phone"]})
    row = run_round(case, job)
    assert row["status"] == "done" and row["delivery_status"] == "sent"
    (ring,) = row["notice_outcomes"]["rings"]["result"]
    assert ring["status"] == "rejected" and ring["text"].startswith("电话加急没打出去：")
    flush_attention(case.agent, job["job_id"])
    flush_attention(case.agent, job["job_id"])
    (said,) = [text for text in heard(case) if "没打出去" in text]
    assert said.endswith("的通知已经发出，但电话加急没打出去：公司的加急额度用完了。")
    assert len(case.transport.rings) == 1 and pending(case, job, "notice_unreached") == []
    # 下一轮照常：再发现一次，再试一次，再说一次。
    again = run_round(case, job, text="库存只剩 2 件")
    flush_attention(case.agent, job["job_id"])
    assert again["run_id"] != row["run_id"] and len(case.transport.rings) == 2
    assert len([text for text in heard(case) if "没打出去" in text]) == 2


@pytest.mark.parametrize("owner", OWNERS)
def test_access_taken_away_later_keeps_the_monitor_running_and_says_why(tmp_path, monkeypatch, owner):
    case = reach_case(tmp_path, monkeypatch, owner)
    job = create(case, FULL)
    case.access.reason = "管理员收回了通知机器人的使用权"
    row = run_round(case, job)
    assert row["status"] == "done" and row["delivery_status"] == "sent"
    assert case.transport.texts()[0] == "库存只剩 3 件"  # 先看到结果，再看到谁没通知到
    assert case.transport.texts(NOTIFY_CHANNEL) == []
    assert [person["status"] for person in row["notice_outcomes"]["people"][""]] == ["refused", "refused"]
    (said,) = [text for text in heard(case) if "收回了" in text]
    assert "没有通知到 张三、李四：管理员收回了通知机器人的使用权" in said and "你自己的通知和后续轮次不受影响" in said


@pytest.mark.parametrize("owner", OWNERS)
def test_one_unreachable_person_does_not_stop_the_other(tmp_path, monkeypatch, owner):
    case = reach_case(tmp_path, monkeypatch, owner)
    case.transport.refusals["on_zhang"] = {"delivery_status": "failed", "error_code": "CHANNEL_RECIPIENT_REJECTED",
                                          "effect_outcome": "not_started", "provider_code": 230013}
    job = create(case, FULL)
    row = run_round(case, job)
    people = {person["label"]: person for person in row["notice_outcomes"]["people"][""]}
    assert people["张三"]["status"] == "refused" and people["李四"] == OK_PEOPLE[1]
    (said,) = [text for text in heard(case) if "没有通知到" in text]
    assert "张三" in said and "李四" not in said


@pytest.mark.parametrize("owner", OWNERS)
def test_a_hanging_notify_bot_blocks_neither_this_run_nor_the_next(tmp_path, monkeypatch, owner):
    case = reach_case(tmp_path, monkeypatch, owner)
    gate, entered, deliver = threading.Event(), threading.Event(), case.transport.deliver

    def slow(context, envelope):
        if context.channel == NOTIFY_CHANNEL:
            entered.set()
            assert gate.wait(60)
        return deliver(context, envelope)

    case.transport.deliver = slow
    job = create(case, FULL)
    first = run_round(case, job, settle=False)
    assert entered.wait(60) and first["status"] == "done" and first["delivery_status"] == "sent"
    second = run_round(case, job, text="库存只剩 2 件", settle=False)
    assert second["run_id"] != first["run_id"] and second["status"] == "done"
    assert case.transport.texts() == ["库存只剩 3 件", "库存只剩 2 件"]
    assert [person["status"] for person in latest(case, job).get("notice_outcomes", {}).get("people", {}).get("", [])] == []
    gate.set()
    case.senders.settle()
    assert sorted(case.transport.texts(NOTIFY_CHANNEL)) == ["库存只剩 2 件", "库存只剩 2 件", "库存只剩 3 件", "库存只剩 3 件"]


@pytest.mark.parametrize("owner", OWNERS)
def test_a_temporary_fault_is_retried_with_the_same_key_then_given_up_and_told_once(tmp_path, monkeypatch, owner):
    case = reach_case(tmp_path, monkeypatch, owner)
    case.transport.refusals["on_li"] = {"delivery_status": "failed", "error_code": "CHANNEL_SEND_FAILED"}
    job = create(case, FULL)
    row = run_round(case, job)
    waiting = pending(case, job)[0]
    assert row["notice_outcomes"]["people"][""][1]["status"] == "pending" and waiting["attempts"] == 1
    clock = waiting["retry_at"]
    # 没到时间不重试；到时间后同一投递键再试，已经收到的人不再发。
    notice_reach.send_people_notices(case.agent, job["job_id"], case.transport, now=clock - 1)
    assert pending(case, job)[0]["attempts"] == 1
    while waiting := next(iter(pending(case, job)), None):
        notice_reach.send_people_notices(case.agent, job["job_id"], case.transport, now=waiting["retry_at"])
    calls = [context for context, _envelope in case.transport.calls if context.channel == NOTIFY_CHANNEL]
    assert len([call for call in calls if call.target == "on_zhang"]) == 1
    tries = [call.idempotency_key for call in calls if call.target == "on_li"]
    assert len(tries) == 9 and len(set(tries)) == 1
    (said,) = [text for text in heard(case) if "没有通知到" in text]
    assert "没有通知到 李四：通知机器人暂时发不出去（CHANNEL_SEND_FAILED）" in said
    assert latest(case, job)["notice_outcomes"]["people"][""][1]["status"] == "failed"


def test_a_temporary_fault_that_clears_reaches_the_person_late(tmp_path, monkeypatch):
    case = reach_case(tmp_path, monkeypatch, "feishu-user")
    case.transport.refusals["on_li"] = OSError("synthetic")
    job = create(case, FULL)
    run_round(case, job)
    case.transport.refusals.clear()
    notice_reach.send_people_notices(case.agent, job["job_id"], case.transport, now=pending(case, job)[0]["retry_at"])
    assert latest(case, job)["notice_outcomes"]["people"] == {"": OK_PEOPLE}
    assert not [text for text in heard(case) if "没有通知到" in text]


def test_a_flood_of_unsent_notices_gives_up_the_oldest_and_says_so(tmp_path, monkeypatch):
    case = reach_case(tmp_path, monkeypatch, "feishu-user")
    job = create(case, {"notify": {"people": [PHONE]}})
    monkeypatch.setattr(notice_reach, "submit_people_notices", lambda *_args: None)
    for number in range(18):
        notice_reach.queue_people(case.agent, {"run_id": f"srun_{number}", "job_id": job["job_id"],
                                               "delivery_extras": job["delivery_extras"]}, f"第 {number} 条", now=1000 + number)
    assert [row["run_id"] for row in pending(case, job)] == [f"srun_{number}" for number in range(2, 18)]
    given_up = attention(case, job)["notice_outcomes"]["srun_0"]["people"][""]
    assert given_up == [{"label": "张三", "status": "failed", "reason": "积压的通知太多，不再重试"}]
    assert len(pending(case, job, "notice_unreached")) == 1 and attention(case, job)["people_missed"]["rounds"] == 2


# ---- 监控自己失败 ----

@pytest.mark.parametrize("owner", OWNERS)
@pytest.mark.parametrize("on_failure", [False, True])
def test_failure_notices_ring_only_when_the_job_says_so(tmp_path, monkeypatch, owner, on_failure):
    case = reach_case(tmp_path, monkeypatch, owner)
    job = create(case, {**FULL, **({"urgent_on_failure": True} if on_failure else {})})
    failed = {"run_id": "srun_failed", "status": "failed", "error_code": "SYNTHETIC", "delivery_status": "sent"}

    def feed(run, now):
        case.repo.update_job_attention(job["job_id"], lambda current: apply_attention(current, run, now=now), now=now)
        assert flush_attention(case.agent, job["job_id"], now=now)

    feed(failed, 2000)
    feed({**failed, "run_id": "srun_again"}, 2600)  # 同一原因再失败不重复提醒，也就不再响
    rings = [("feishu", TARGET[owner], "phone", _ringing_people(owner))] if on_failure else []
    assert case.transport.rings == rings
    # 失败提醒只说给创建人听，从不转告别人；多目标或加急时失败单独提醒，不被那一轮的回复顶替。
    assert case.transport.texts(NOTIFY_CHANNEL) == []
    outcomes = attention(case, job).get("notice_outcomes", {})
    assert outcomes == ({"srun_failed": {"rings": {"failure": [{"kind": "phone", "status": "confirmed", "text": "电话加急已打出"}]},
                                         "people": {}, "told": []}} if on_failure else {})
    feed({"run_id": "srun_ok", "status": "done"}, 3200)  # 恢复提醒从不加急
    assert any("已恢复正常" in text for text in heard(case)) and case.transport.rings == rings


def test_uncertain_and_change_notices_never_ring(tmp_path, monkeypatch):
    case = reach_case(tmp_path, monkeypatch, "feishu-user")
    job = create(case, {"urgent": ["phone"], "urgent_on_failure": True})
    unknown = {"run_id": "srun_lost", "status": "unknown", "error_code": "SCHEDULER_RUN_OUTCOME_UNKNOWN"}
    case.repo.update_job_attention(job["job_id"], lambda current: apply_attention(current, unknown, now=2000), now=2000)
    outcome, payload = schedule(case, "update", job_id=job["job_id"], prompt="检查两个仓库", description="检查两个仓库的库存。")
    assert outcome.ok, payload
    assert flush_attention(case.agent, job["job_id"], now=4000)
    assert len(case.transport.texts()) == 2 and case.transport.rings == []


def test_one_failed_run_rings_once_even_when_it_also_pauses_the_monitor(tmp_path, monkeypatch):
    case = reach_case(tmp_path, monkeypatch, "feishu-user")
    job = create(case, {"urgent": ["phone"], "urgent_on_failure": True})
    failed = {"run_id": "srun_failed", "status": "failed", "error_code": "SYNTHETIC"}
    case.repo.update_job_attention(job["job_id"], lambda current: apply_attention(
        {**current, "notice_policy": {"same_cause_pause_after": 1}}, failed, now=2000), now=2000)
    assert flush_attention(case.agent, job["job_id"], now=2000)
    assert len(case.transport.texts()) == 2 and len(case.transport.rings) == 1


# ---- 中断和重入 ----

class _Crash(BaseException):
    """进程在这里没了：不是任何代码会处理的错误。"""


def _crash_after(function, *, before=False):
    def crashed(*args, **kwargs):
        if not before:
            function(*args, **kwargs)
        raise _Crash
    return crashed


@pytest.mark.parametrize("owner", OWNERS)
@pytest.mark.parametrize("point", ["before_people", "people_queued", "message_sent", "rings_recorded", "reply_frozen"])
def test_a_crash_at_any_point_of_the_result_rings_nobody_twice_and_forgets_nobody(tmp_path, monkeypatch, owner, point):
    from agent_py_agent.agent.conversation import background_delivery

    case = reach_case(tmp_path, monkeypatch, owner)
    job = create(case, FULL)
    run = _started(case, job)
    submit = notice_reach.submit_people_notices
    monkeypatch.setattr(notice_reach, "submit_people_notices", lambda *_args: None)
    with monkeypatch.context() as patch:
        if point == "before_people":
            patch.setattr(notice_reach, "queue_people", _crash_after(notice_reach.queue_people, before=True))
        elif point == "people_queued":
            patch.setattr(notice_reach, "queue_people", _crash_after(notice_reach.queue_people))
        elif point == "message_sent":
            patch.setattr(notice_reach, "finish_result_notice", _crash_after(notice_reach.finish_result_notice, before=True))
        elif point == "rings_recorded":
            patch.setattr(notice_reach, "finish_result_notice", _crash_after(notice_reach.finish_result_notice))
        else:
            patch.setattr(background_delivery, "_commit_background_response",
                          _crash_after(background_delivery._commit_background_response, before=True))
        with pytest.raises(_Crash):
            _record(case, run, "库存只剩 3 件", status="completed")
    assert len(case.transport.texts(NOTIFY_CHANNEL)) == 0
    # 重启后同一唤醒再交一次同一份结果，已经冻结的就从冻结的那份继续；待办由后台扫描接着发。
    monkeypatch.setattr(notice_reach, "submit_people_notices", submit)
    (signal,) = [row for row in case.agent.conversation_store.wakes.pending() if row.root_task_id == run["run_id"]]
    cached = background_delivery.cached_owner_delivery(signal)
    _record(case, run, "库存只剩 3 件", status="completed",
            frozen_retry=background_delivery.frozen_owner_delivery(cached) if cached else None)
    _AttentionWake(job["job_id"]).publish(case.agent.scheduler_service)
    case.senders.settle()
    assert len([ring for ring in case.transport.rings if ring[0] == "feishu"]) == 1
    assert case.transport.texts() == ["库存只剩 3 件"]
    assert sorted(ring[1:3] for ring in case.transport.rings if ring[0] == NOTIFY_CHANNEL) == [("on_li", "sms"), ("on_zhang", "sms")]
    outcome = attention(case, job)["notice_outcomes"][run["run_id"]]
    assert outcome["rings"]["result"][0]["status"] == "confirmed" and outcome["people"] == {"": OK_PEOPLE}


def test_a_crash_between_two_people_finishes_with_the_second_only(tmp_path, monkeypatch):
    case = reach_case(tmp_path, monkeypatch, "feishu-user")
    job = create(case, {"notify": NOTIFY})
    deliver = case.transport.deliver

    def dies_before_li(context, envelope):
        if context.target == "on_li":
            raise _Crash
        return deliver(context, envelope)

    monkeypatch.setattr(notice_reach, "submit_people_notices", lambda *_args: None)
    run_round(case, job)
    case.transport.deliver = dies_before_li
    with pytest.raises(_Crash):
        notice_reach.send_people_notices(case.agent, job["job_id"], case.transport)
    assert len(pending(case, job)) == 1
    case.transport.deliver = deliver
    notice_reach.send_people_notices(case.agent, job["job_id"], case.transport)
    assert [ring[1:3] for ring in case.transport.rings if ring[0] == NOTIFY_CHANNEL] == [("on_zhang", "sms"), ("on_li", "sms")]
    assert latest(case, job)["notice_outcomes"]["people"] == {"": OK_PEOPLE}


def test_a_restarted_process_sends_what_was_left_from_the_books(tmp_path, monkeypatch):
    from agent_py_agent.agent.core import SimpleAgent

    case = reach_case(tmp_path, monkeypatch, "feishu-user")
    job = create(case, FULL)
    with monkeypatch.context() as patch:
        patch.setattr(notice_reach, "submit_people_notices", lambda *_args: None)
        run_round(case, job)
    assert case.repo._store_snapshot(readonly=True)["health_due"][job["job_id"]] > 0  # 重启后由原到期索引唤起
    restarted = SimpleAgent(case.agent.config, tmp_path)
    restarted.delivery_service = case.transport
    _AttentionWake(job["job_id"]).publish(restarted.scheduler_service)
    case.senders.settle()
    assert len(case.transport.texts(NOTIFY_CHANNEL)) == 2 and pending(case, job) == []


def test_a_busy_ledger_never_fails_or_repeats_the_run(tmp_path, monkeypatch):
    case = reach_case(tmp_path, monkeypatch, "feishu-user")
    job = create(case, FULL)

    def busy(*_args, **_kwargs):
        raise SchedulerStateError("synthetic", error_code="SCHEDULER_STORE_BUSY")

    monkeypatch.setattr(case.repo, "update_job_attention", busy)
    row = run_round(case, job)
    # 主通知已经发出；转告还欠着，所以这一轮的投递先记成待完成，补上后改成已发（见 test_monitor_reach_debts）。
    assert row["status"] == "done" and row["delivery_status"] == "pending"
    assert case.transport.texts() == ["库存只剩 3 件"] and len(case.transport.rings) == 1


# ---- 其它入口 ----

@pytest.mark.parametrize("owner", ["feishu-user", "feishu-group"])
def test_a_message_the_model_sent_itself_does_not_replace_the_ringing_reply(tmp_path, monkeypatch, owner):
    from agent_py_agent.agent.conversation import runtime

    case = reach_case(tmp_path, monkeypatch, owner)
    job = create(case, FULL)
    sent = {"delivery_status": "sent", "source_owner_delivery": True, "receipt_id": "tool-1", "content": "工具自己发的"}
    monkeypatch.setattr(runtime, "committed_source_replies", lambda *_args, **_kwargs: (sent,))
    row = run_round(case, job)
    assert row["status"] == "done" and case.transport.texts() == ["库存只剩 3 件"]
    assert [ring[0] for ring in case.transport.rings].count("feishu") == 1


def test_a_kept_setting_on_a_local_reply_is_reported_instead_of_ignored(tmp_path, monkeypatch):
    """命令行直接把通知改回本机会话：加急打不出去，要告诉创建人，不能当没这回事。"""
    case = reach_case(tmp_path, monkeypatch, "tui-admin")
    job = create(case, {"urgent": ["phone"]})
    case.repo.update_job(job["job_id"], patch={"delivery": {"mode": "origin"}}, expected_version=None)
    row = run_round(case, job)
    assert row["notice_outcomes"]["rings"]["result"] == [
        {"kind": "phone", "status": "unsupported", "text": "电话加急没打出去：这个通道不支持"}]
    flush_attention(case.agent, job["job_id"])
    assert len([text for text in heard(case) if "电话加急没打出去：这个通道不支持" in text]) == 1


def test_an_archive_only_monitor_still_tells_the_other_people(tmp_path, monkeypatch):
    case = reach_case(tmp_path, monkeypatch, "feishu-user")
    job = create(case, {"mode": "local", "notify": {"people": [PHONE]}})
    row = run_round(case, job)
    assert row["delivery_status"] == "local_only" and case.transport.texts() == []
    assert case.transport.messages == [(NOTIFY_CHANNEL, "on_zhang", "库存只剩 3 件")] and case.transport.rings == []


@pytest.mark.parametrize("owner", ["feishu-user", "feishu-group", "tui-admin"])
@pytest.mark.parametrize("mode", ["local", "origin"])
def test_the_creator_hears_about_an_unreached_person_even_without_a_notice_of_his_own(tmp_path, monkeypatch, owner, mode):
    """只留档的监控、通知写在本机会话里的监控：有人没通知到，照样在原提醒渠道说一次。"""
    case = reach_case(tmp_path, monkeypatch, owner)
    case.transport.refusals["on_zhang"] = {"delivery_status": "failed", "error_code": "CHANNEL_RECIPIENT_REJECTED",
                                          "effect_outcome": "not_started", "provider_code": 230013}
    outcome, payload = schedule(case, "create", delivery={"mode": mode, "notify": {"people": [PHONE]}})
    assert outcome.ok, payload
    row = run_round(case, case.repo.get_job(payload["job"]["job_id"]))
    assert row["notice_outcomes"]["people"][""][0]["status"] == "refused"
    assert len([text for text in heard(case) if "没有通知到 张三：" in text]) == 1


def test_attachments_are_named_because_the_notify_bot_sends_text_only(tmp_path, monkeypatch):
    case = reach_case(tmp_path, monkeypatch, "feishu-user")
    job = create(case, {"notify": {"people": [PHONE]}})
    run = _started(case, job)
    report = tmp_path / "report.txt"
    report.write_text("ok", encoding="utf-8")
    _record(case, run, "周报好了", status="completed", delivery_artifacts=(
        {"ok": True, "artifact_id": "a1", "path": str(report), "name": "report.txt", "kind": "file", "sha256": "0" * 64, "size_bytes": 2},))
    assert case.transport.texts(NOTIFY_CHANNEL) == ["周报好了\n\n（附件 report.txt 没有随通知机器人发出，请向发起人索取。）"]


def test_no_person_or_text_reaches_the_logs(tmp_path, monkeypatch, caplog):
    case = reach_case(tmp_path, monkeypatch, "feishu-user")
    case.transport.refusals["on_li"] = OSError("li.si@example.com")
    with caplog.at_level("DEBUG"):
        job = create(case, FULL)
        run_round(case, job)
    text = caplog.text + json.dumps([record.__dict__ for record in caplog.records], default=str)
    assert not [secret for secret in (PHONE, MAIL, "on_zhang", "on_li") if secret in text]


def test_the_creator_view_changes_only_who_is_asking(tmp_path, monkeypatch):
    case = reach_case(tmp_path, monkeypatch, "feishu-group")
    job = create(case, {})
    view = notice_reach._CreatorView(case.agent, job)
    assert view._current_run_params.host_channel_actor.actor_id == "ou_creator"
    assert view.home_paths is case.agent.home_paths and view.delivery_service is case.transport
    local = notice_reach._CreatorView(case.agent, {**job, "creator": {"local": True}})
    assert local._current_run_params == SimpleNamespace(host_channel_actor=None)
