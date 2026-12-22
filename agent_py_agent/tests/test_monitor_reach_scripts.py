"""不经过模型的监控：同样的通知设置照样加急和转告；脚本自己的一条消息可以带 urgent 和 notify，但不能加新的人。"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.adapter import delivery as host_delivery
from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.attempt.sandbox import AttemptExecutionSandbox
from agent_py_agent.agent.capability import channel_message_tool
from agent_py_agent.agent.conversation.background_delivery import flush_attention
from agent_py_agent.agent.conversation.channels import UrgentOutcome
from agent_py_agent.agent.delivery.registry import NOTIFY_CHANNEL
from agent_py_agent.agent.scheduler import notice_reach
from agent_py_agent.agent.scheduler.execution_policy import resolve_execution_target
from agent_py_agent.agent.scheduler.monitor_state import MonitorAssetChange
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest
from agent_py_agent.agent.workflows import script_runner
from agent_py_agent.tests._monitor_reach import (
    MAIL,
    PHONE,
    TARGET,
    attention,
    heard,
    latest,
    reach_case,
    schedule,
)

NOTIFY = {"people": [PHONE, MAIL], "urgent": ["sms"]}
LOW = "库存只剩 3 件"
# 群空间没有 scripts 工具，建不了直接运行脚本的监控；群里的加急对象见本文件最后一条和 test_monitor_reach_runs。
SCRIPT_OWNERS = ("feishu-user", "tui-admin")


@pytest.fixture
def make(tmp_path, monkeypatch):
    """建一个直接运行固定脚本的监控。脚本进程和宿主受理是真的；只去掉操作系统沙箱（测试机以 root 运行，装不上），
    宿主持久投递由同一个投递服务替身承接。"""
    monkeypatch.setattr(script_runner, "_can_apply_sandbox", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(AttemptExecutionSandbox, "build_argv", lambda _self, argv: argv)
    records = {}

    def deliver_host_envelope(service, _store, context, envelope, **_options):
        receipt = service.deliver(context, envelope)
        records["host-delivery:" + context.idempotency_key] = (
            (context.channel, context.target, channel_message_tool._host_payload_digest(envelope)), receipt.delivery_status)
        return receipt

    monkeypatch.setattr(host_delivery, "deliver_host_envelope", deliver_host_envelope)
    monkeypatch.setattr(channel_message_tool, "_stored_host_delivery", lambda _store, ref: records.get(ref))

    def build(owner, output, *, extras=None, delivery=None, effects="idempotent"):
        case = reach_case(tmp_path, monkeypatch, owner, enable_tools=True)
        home = case.agent.home_paths.owner_home_dir
        ScriptStore(home, workspace_root=tmp_path).save_script(
            AssetDescriptor(id="stock", kind="script", name="库存脚本", metadata={"effects": effects}),
            f"import json\nprint(json.dumps({output!r}))\n")
        target, _ = resolve_execution_target(case.agent, {"kind": "script", "asset_id": "stock", "input_ref": {"inputs": {}}})
        job, _ = case.repo.create_job(SchedulerJobCreateRequest(
            name="库存脚本监控", prompt="库存脚本监控", thread_id=case.source.thread_id, source_thread_id=case.source.thread_id,
            schedule={"kind": "every", "every_seconds": 600, "anchor_at": 1000, "timezone": "UTC"}, now=900.0,
            delivery=delivery or case.delivery, execution_target=target, asset_change=MonitorAssetChange(description="合成监控说明"),
            creator={"local": True} if owner == "tui-admin" else {"channel": "feishu", "actor_id": "ou_creator"}))
        if extras:
            outcome, payload = schedule(case, "update_delivery", job_id=job["job_id"], delivery=extras)
            assert outcome.ok, payload
        return case, case.repo.get_job(job["job_id"])
    return build


def _round(case, job):
    now = max(float(case.repo.get_job(job["job_id"])["next_run_at"]), 1000.0)
    case.agent.scheduler_service.enqueue_ready_runs(now=now)
    case.scheduler.tick(now=now + 1)
    case.scheduler.tick(now=now + 2)
    case.senders.settle()
    return latest(case, job)


@pytest.mark.parametrize("owner", SCRIPT_OWNERS)
def test_a_monitor_without_a_model_rings_by_phone_and_notifies_two_others(make, owner):
    case, job = make(owner, {"finding": LOW}, extras={"urgent": ["phone"], "notify": NOTIFY})
    row = _round(case, job)
    assert row["status"] == "done" and row["model_call_count"] == 0 and case.agent.backend.prompts == []
    assert [ring for ring in case.transport.rings if ring[0] == "feishu"] == [("feishu", TARGET[owner], "phone", ())]
    assert sorted(ring[1:3] for ring in case.transport.rings if ring[0] == NOTIFY_CHANNEL) == [("on_li", "sms"), ("on_zhang", "sms")]
    (main,) = case.transport.texts()
    assert LOW in main and case.transport.texts(NOTIFY_CHANNEL) == [main, main]
    outcome = row["notice_outcomes"]
    assert outcome["rings"]["result"][0]["text"] == "电话加急已打出"
    assert [person["status"] for person in outcome["people"][""]] == ["sent", "sent"]


@pytest.mark.parametrize("owner", SCRIPT_OWNERS)
def test_a_quiet_script_round_reaches_nobody(make, owner):
    case, job = make(owner, {"finding": ""}, extras={"mode": "origin", "reply_policy": "explicit", "notify": NOTIFY})
    row = _round(case, job)
    assert row["status"] == "done" and row["delivery_status"] == "suppressed", row
    assert case.transport.messages == [] and "notice_outcomes" not in row


def _intent(**fields):
    return {"protocol_version": "script-output.v1", "result": {"ok": True},
            "delivery_intents": [{"request_key": "low-stock", "message": LOW, **fields}]}


@pytest.mark.parametrize("owner", SCRIPT_OWNERS)
def test_a_script_message_carries_its_own_urgent_and_the_monitors_people(make, owner):
    quiet = {"mode": "origin", "reply_policy": "explicit"}
    case, job = make(owner, _intent(urgent=["phone"], notify={"people": ["李四"], "urgent": ["app"]}),
                     extras={**quiet, "notify": {"people": [PHONE, MAIL]}})
    row = _round(case, job)
    assert row["status"] == "done" and row["model_call_count"] == 0, row
    assert sorted(case.transport.rings) == [("feishu", TARGET[owner], "phone", ()), (NOTIFY_CHANNEL, "on_li", "app", ())]
    assert sorted(case.transport.messages) == [("feishu", TARGET[owner], LOW), (NOTIFY_CHANNEL, "on_li", LOW)]
    outcome = row["notice_outcomes"]
    ((key, rows),) = outcome["rings"].items()
    assert key.startswith("script:") and "low-stock" not in key and rows[0]["text"] == "电话加急已打出"
    ((_key, people),) = outcome["people"].items()
    assert people == [{"label": "李四", "status": "sent", "rings": [{"kind": "app", "status": "confirmed", "text": "应用内加急已发出"}]}]
    _outcome, shown = schedule(case, "history", job_id=job["job_id"])
    assert shown["runs"][0]["notice_outcome"].startswith("脚本消息的电话加急已打出；通知机器人：李四 已通知")


@pytest.mark.parametrize("owner", SCRIPT_OWNERS)
def test_a_script_cannot_add_people(make, owner):
    case, job = make(owner, _intent(notify={"people": ["张三", "13900005678", "boss@example.com"]}),
                     extras={"notify": {"people": [PHONE]}})
    case.lookups.clear()
    row = _round(case, job)
    # 名单里的人照样收到；多写的人没有去查、没有联系，创建人听到一次，记录里没有号码和邮箱。
    assert row["status"] == "done" and case.transport.rings == [] and case.lookups == []
    assert {target for channel, target, _text in case.transport.messages if channel == NOTIFY_CHANNEL} == {"on_zhang"}
    people = next(rows for key, rows in row["notice_outcomes"]["people"].items() if key)
    assert [(person["label"], person["status"]) for person in people] == [
        ("张三", "sent"), ("第 2 个（尾号 5678）", "refused"), ("第 3 个（邮箱）", "refused")]
    assert "13900005678" not in json.dumps(attention(case, job), ensure_ascii=False)
    (said,) = [text for text in heard(case) if "不在这个监控的通知名单里" in text]
    assert "没有通知到 第 2 个（尾号 5678）、第 3 个（邮箱）" in said


@pytest.mark.parametrize("owner", SCRIPT_OWNERS)
def test_a_script_message_says_itself_who_was_not_told_when_the_ledger_is_down(make, monkeypatch, owner):
    """脚本消息没有冻结重投可以补账：发给创建人的这条消息和脚本回执里当场说清楚。"""
    from agent_py_agent.agent.scheduler.repository import SchedulerStateError

    case, job = make(owner, _intent(urgent=["phone"], notify={}), extras={"notify": {"people": [PHONE, MAIL]}})
    real = case.repo.update_job_attention

    def busy(*_args, **_kwargs):
        raise SchedulerStateError("synthetic", error_code="SCHEDULER_STORE_BUSY")

    reach_queue = notice_reach.ScriptReach.queue_people

    def down_while_queueing(*args):
        monkeypatch.setattr(case.repo, "update_job_attention", busy)
        try:
            return reach_queue(*args)
        finally:
            monkeypatch.setattr(case.repo, "update_job_attention", real)

    monkeypatch.setattr(notice_reach.ScriptReach, "queue_people", down_while_queueing)
    row = _round(case, job)
    said = f"{LOW}\n\n（没有通知到 张三、李四：监控账暂时写不进去，请自己转告。）"
    assert row["status"] == "done" and case.transport.texts().count(said) == 1
    assert LOW not in case.transport.texts(NOTIFY_CHANNEL)
    assert [ring[2] for ring in case.transport.rings if ring[0] == "feishu"] == ["phone"]


def test_a_script_naming_people_for_a_monitor_without_a_list_is_answered(make):
    case, job = make("feishu-user", _intent(notify={}))
    row = _round(case, job)
    assert row["status"] == "done" and case.transport.texts(NOTIFY_CHANNEL) == [] and LOW in case.transport.texts()
    assert len([text for text in heard(case) if "这个监控没有设置通知名单" in text]) == 1


def test_a_failed_script_ring_is_told_once_and_does_not_fail_the_script(make):
    case, job = make("feishu-user", _intent(urgent=["phone"]))
    case.transport.ring_answers[("feishu", "phone")] = UrgentOutcome("phone", "unknown")
    row = _round(case, job)
    flush_attention(case.agent, job["job_id"])
    assert row["status"] == "done"
    assert len([text for text in heard(case) if "电话加急没有得到答复，可能已经提醒过对方，不会再重复" in text]) == 1


@pytest.mark.parametrize("fields", [
    {"urgent": "phone"}, {"urgent": ["call"]}, {"notify": ["张三"]}, {"notify": {"people": "张三"}}, {"notify": {"people": [""]}},
    {"notify": {"urgent": ["call"]}}, {"notify": {"phone": "1"}}, {"ring": True},
])
def test_wrong_script_fields_refuse_the_whole_output_before_anything_is_sent(fields):
    output = json.dumps(_intent(**fields), ensure_ascii=False)
    assert script_runner._parse_result_envelope(output, {})[1:] == ((), "SCRIPT_INVALID_JSON")


def test_script_messages_without_the_fields_reach_the_host_exactly_as_before():
    seen = []
    runner = SimpleNamespace(delivery_handler=lambda **request: seen.append(request) or {"operation_ref": "host-delivery:1", "status": "sent"},
                             workspace_root=None, owner_home=None)
    _output, intents, error = script_runner._parse_result_envelope(json.dumps(_intent()), {})
    assert error == "" and set(intents[0]) == {"request_key", "message", "output_refs", "status"}
    script_runner.ScriptRunner._admit_delivery(runner, intents, {}, {}, {"run_id": "r", "task_id": "t"})
    assert seen == [{"run_id": "r", "task_id": "t", "request_key": "low-stock", "message": LOW, "attachments": ()}]


def test_a_script_outside_a_monitor_says_that_notify_has_no_list(tmp_path, monkeypatch):
    from agent_py_agent.agent.scheduler.notice_reach import ScriptReach

    case = reach_case(tmp_path, monkeypatch, "feishu-user")
    reach = ScriptReach.of(case.agent, "task-of-a-chat", "key")
    message, told = reach.queue_people({"people": ["张三"]}, LOW, ())
    assert reach.run is None and message == LOW and "notify 只在监控里有效" in told["notify"]
    assert reach.finish([{"kind": "phone", "status": "confirmed", "text": "电话加急已打出"}]) is None
    assert reach.ring_fields(["phone"]) == {"urgent": ("phone",), "urgent_people": ()} and reach.ring_fields(()) == {}


def test_a_message_in_a_group_rings_only_the_person_who_asked(tmp_path, monkeypatch):
    from agent_py_agent.agent.scheduler.notice_reach import ScriptReach

    case = reach_case(tmp_path, monkeypatch, "feishu-group")
    reach = ScriptReach.of(case.agent, "task-of-a-chat", "key")
    assert reach.ring_fields(["sms", "phone"]) == {"urgent": ("sms", "phone"), "urgent_people": ("ou_creator",)}
